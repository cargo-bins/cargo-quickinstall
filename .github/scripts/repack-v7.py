#!/usr/bin/env python3
"""Repacks the V7 tarballs of old releases as ustar, see repack-v7.yml.

Packages built before #745 are V7 tarballs. Strict tar readers refuse V7, so
cargo-binstall keeps a decoder for it only for these. This rewrites each one as
ustar with the same members: name, bytes, mode, ids and mtime, and replaces it
and its signature in place.

    prune LIST              finish or undo the swaps a failed run left, then
                            delete the releases and tarballs LIST names
    pick LIMIT LIST OUT     list the V7 tarballs left, most downloaded first
    repack PICKED DIR       verify the old signatures, repack up to LIMIT into DIR
    replace DIR             swap the repacked tarballs and their new signatures in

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
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

# #745 merged then. Every tarball uploaded later is ustar, and every one
# before is V7; repack checks the header anyway.
CUTOFF = "2026-11-25T10:59:53Z"
API = "https://api.github.com"
UPLOADS = "https://uploads.github.com"
REPO = os.environ.get("GITHUB_REPOSITORY", "cargo-bins/cargo-quickinstall")
PUBKEY = os.path.join(os.path.dirname(__file__), "..", "..", "minisign.pub")
DRY_RUN = bool(os.environ.get("DRY_RUN"))
# Requests left for the builds, which share the GITHUB_TOKEN limit, see
# cronjob.yml.
RESERVE = 400
# Builds upload too, and the secondary rate limit allows 500 content-creating
# requests an hour, so write at most this many a run.
MAX_WRITES = 300
# Two uploads under temporary names, two deletes, two renames.
WRITES_PER_TARBALL = 6
# Secondary rate limit: at most 80 content-creating requests a minute.
WRITE_INTERVAL = 1.0
# The new pair is uploaded under these names first, see swap().
TEMP = ".repack"


def set_output(name, value):
    print(f"{name}={value}")
    if "GITHUB_OUTPUT" in os.environ:
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"{name}={value}\n")


def request(method, url, data=None, content_type=None):
    """Calls the API, retrying what may pass. A request that still fails
    raises, which stops the batch; prune repairs a half-done swap in the next
    run."""
    if method != "GET":
        if DRY_RUN:
            print(f"dry run: {method} {url}")
            return None
        time.sleep(WRITE_INTERVAL)
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("Authorization", "Bearer " + os.environ["GH_TOKEN"])
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    if content_type:
        req.add_header("Content-Type", content_type)
    for attempt in range(5):
        wait = 5 * 2**attempt
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                body = resp.read()
            return json.loads(body) if body else None
        except urllib.error.HTTPError as e:
            # An earlier try went through after all.
            if method == "DELETE" and e.code == 404 and attempt:
                return None
            limited = e.code == 429 or (
                e.code == 403
                and "rate limit" in e.read().decode(errors="replace").lower()
            )
            # A retried upload would clash with the half-made asset, which
            # prune removes.
            if not (limited or e.code >= 500) or method == "POST" or attempt == 4:
                raise
            wait = max(wait, int(e.headers.get("Retry-After") or 0))
        except OSError:
            if method == "POST" or attempt == 4:
                raise
        time.sleep(wait)


def download(url):
    # Release downloads are public: never send the token to the CDN.
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=300) as resp:
                return resp.read()
        except OSError:
            if attempt == 2:
                raise
            time.sleep(5)


def remaining_requests():
    return request("GET", f"{API}/rate_limit")["resources"]["core"]["remaining"]


def list_releases():
    """Returns the releases, and whether that is all of them."""
    releases = {}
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
            return list(releases.values()), False
        if not batch:
            return list(releases.values()), True
        # A release made while listing shifts the pages.
        for rel in batch:
            releases[rel["id"]] = rel
        page += 1


def verified(data, sig, name):
    """Whether sig is the key's signature of data, made for a file called
    name, which cargo-binstall checks too."""
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "f")
        with open(path, "wb") as f:
            f.write(data)
        with open(path + ".sig", "wb") as f:
            f.write(sig)
        ok = subprocess.run(
            ["minisign", "-V", "-q", "-p", PUBKEY, "-m", path, "-x", path + ".sig"],
            stdout=subprocess.DEVNULL,
        ).returncode == 0
    if not ok:
        return False
    for line in sig.decode(errors="replace").splitlines():
        if line.startswith("trusted comment: "):
            return f"file:{name}" in line.split("\t")
    return False


def delete(asset_id):
    request("DELETE", f"{API}/repos/{REPO}/releases/assets/{asset_id}")


def rename(asset_id, name):
    request(
        "PATCH",
        f"{API}/repos/{REPO}/releases/assets/{asset_id}",
        data=json.dumps({"name": name}).encode(),
        content_type="application/json",
    )


def upload(release_id, path, name):
    with open(path, "rb") as f:
        data = f.read()
    # `+`, as in cargo-c-0.10.18+cargo-0.92.0, would decode to a space.
    query = urllib.parse.quote(name, safe="")
    return request(
        "POST",
        f"{UPLOADS}/repos/{REPO}/releases/{release_id}/assets?name={query}",
        data=data,
        content_type="application/octet-stream",
    )


def swap(assets, name, tarball_id, sig_id):
    """Replaces the old pair with the new one, uploaded under TEMP names.

    Signature first: while it is missing, clients install the old tarball
    unverified, as they do any unsigned one, and they never see the new
    tarball with the old signature. While the tarball is missing,
    cargo-binstall falls back to its next strategy. Every step can be
    repeated, so prune finishes a swap that stopped halfway."""
    if name + ".sig" in assets:
        delete(assets[name + ".sig"]["id"])
    if name in assets:
        delete(assets[name]["id"])
    rename(tarball_id, name)
    rename(sig_id, name + ".sig")


def repair(rel):
    """Finishes or undoes the swaps a failed run left in rel. Returns how many
    requests that took, and how many it left for a person to look at."""
    assets = {a["name"]: a for a in rel["assets"]}
    requests = errors = 0
    for temp, a in list(assets.items()):
        if not temp.endswith(".tar.gz" + TEMP):
            continue
        name = temp.removesuffix(TEMP)
        sig = assets.get(name + ".sig" + TEMP)
        if (
            a["state"] == "uploaded"
            and sig is not None
            and sig["state"] == "uploaded"
            and verified(
                download(a["browser_download_url"]),
                download(sig["browser_download_url"]),
                name,
            )
        ):
            print(f"finishing the swap of {name}")
            swap(assets, name, a["id"], sig["id"])
            requests += 4
        elif name not in assets:
            # The old tarball is already gone, so this may be the only copy.
            print(f"::error::{temp} does not check out and {name} is gone")
            errors += 1
        else:
            print(f"::warning::removing the half-uploaded {temp}")
            delete(a["id"])
            requests += 1
            if sig is not None:
                delete(sig["id"])
                requests += 1
    for temp, sig in assets.items():
        if not temp.endswith(".sig" + TEMP):
            continue
        name = temp.removesuffix(".sig" + TEMP)
        if name + TEMP in assets:
            continue
        tarball = assets.get(name)
        if tarball is None or name + ".sig" in assets:
            # Uploaded without its tarball, or the old pair is still whole.
            print(f"::warning::removing the half-uploaded {temp}")
            delete(sig["id"])
            requests += 1
        elif sig["state"] == "uploaded" and verified(
            download(tarball["browser_download_url"]),
            download(sig["browser_download_url"]),
            name,
        ):
            # The swap stopped after renaming the tarball.
            print(f"finishing the swap of {name}")
            rename(sig["id"], name + ".sig")
            requests += 1
        else:
            # This may be the only signature of the new tarball.
            print(f"::error::{temp} does not check out and {name} has no signature")
            errors += 1
    return requests, errors


def read_list(listing):
    with open(listing) as f:
        return [l.split() for l in f if l.strip() and not l.startswith("#")]


def used_since(tars, downloads):
    """Whether the tarballs were downloaded or rebuilt since LIST was made."""
    if downloads == "-":
        return False
    return (
        sum(a["download_count"] for a in tars) > int(downloads)
        or any(a["created_at"] >= CUTOFF for a in tars)
    )


def prune(listing):
    releases, complete = list_releases()
    budget = min(remaining_requests() - RESERVE, MAX_WRITES)
    errors = 0
    for rel in releases:
        requests, failed = repair(rel)
        budget -= requests
        errors += failed
    # Concurrent builds have made two releases for some tags.
    by_tag = {}
    for rel in releases:
        by_tag.setdefault(rel["tag_name"], []).append(rel)
    deleted = 0
    # Lines can name the same asset twice, through both releases of a tag.
    done_ids = set()
    finished = True
    for line in read_list(listing):
        tag = line[0]
        rels = by_tag.get(tag)
        if rels is None:
            # Not listed: gone, or past the 10,000 the list shows.
            finished &= complete
            continue
        if len(line) == 2:
            tars = [a for rel in rels for a in rel["assets"] if a["name"].endswith(".tar.gz")]
            if used_since(tars, line[1]):
                print(f"keep {tag}: used since")
                continue
            if budget < len(rels) and not DRY_RUN:
                finished = False
                break
            # Keeps the tag, so that a rebuild of the version reuses it.
            for rel in rels:
                request("DELETE", f"{API}/repos/{REPO}/releases/{rel['id']}")
            budget -= len(rels)
            deleted += 1
            print(f"deleted {tag}")
        else:
            name = line[1]
            found = [
                a for rel in rels for a in rel["assets"]
                if a["name"] == name and a["id"] not in done_ids
            ]
            if not found:
                continue
            if any(used_since([a], line[2]) for a in found):
                print(f"keep {name}: used since")
                continue
            # With two releases for the tag, the signature may be in the other.
            sigs = [
                a for rel in rels for a in rel["assets"]
                if a["name"] == name + ".sig" and a["id"] not in done_ids
            ]
            if budget < len(found) + len(sigs) and not DRY_RUN:
                finished = False
                break
            # Signature first, see swap().
            for a in sigs + found:
                delete(a["id"])
                done_ids.add(a["id"])
            budget -= len(found) + len(sigs)
            deleted += 1
            print(f"deleted {name}")
    # Repack starts in the next run, so that this one does not write twice as
    # much as a run should.
    set_output("done", "true" if finished and not deleted else "false")
    if errors:
        sys.exit(f"{errors} half-done swaps need a look, see above")


def pick(limit, listing, out):
    remaining = remaining_requests()
    releases, complete = list_releases()
    remaining -= len(releases) // 100 + 1
    if not complete:
        print("::warning::releases past the first 10,000 are not listed")
    # Skip what prune still deletes, but not what it keeps.
    listed = {tuple(line[:-1]): line[-1] for line in read_list(listing)}
    picked = []
    for rel in releases:
        tag = rel["tag_name"]
        tars = [a for a in rel["assets"] if a["name"].endswith(".tar.gz")]
        if (tag,) in listed and not used_since(tars, listed[(tag,)]):
            continue
        assets = {a["name"]: a for a in rel["assets"]}
        for name, a in assets.items():
            if (
                not name.endswith(".tar.gz")
                or a["created_at"] >= CUTOFF
                or ((tag, name) in listed and not used_since([a], listed[(tag, name)]))
                # prune finishes or undoes this one first.
                or name + TEMP in assets
            ):
                continue
            sig = assets.get(name + ".sig")
            if sig is None:
                print(f"::warning::skip {name}: not signed, so add it to the list")
                continue
            picked.append(
                {
                    "release_id": rel["id"],
                    "name": name,
                    "url": a["browser_download_url"],
                    "sig_url": sig["browser_download_url"],
                    "downloads": a["download_count"],
                }
            )
    picked.sort(key=lambda a: -a["downloads"])
    # Replace also lists each release once.
    limit = min(
        limit,
        max(0, (remaining - RESERVE) // (WRITES_PER_TARBALL + 1)),
        MAX_WRITES // WRITES_PER_TARBALL,
    )
    print(f"{len(picked)} V7 tarballs left, {remaining} requests left, repacking {limit}")
    with open(out, "w") as f:
        json.dump({"limit": limit, "tarballs": picked}, f)
    set_output("count", min(limit, len(picked)))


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


def repack(picked, out_dir):
    with open(picked) as f:
        picked = json.load(f)
    os.makedirs(out_dir, exist_ok=True)
    done = []
    # A tarball skipped for good stays at the top of the list, so go on past
    # it until LIMIT are repacked.
    for a in picked["tarballs"]:
        if len(done) >= picked["limit"]:
            break
        name = a["name"]
        data = download(a["url"])
        # Only re-sign what the key already signed, for this file.
        if not verified(data, download(a["sig_url"]), name):
            print(f"::warning::skip {name}: the signature does not verify")
            continue
        if gzip.decompress(data)[257:265] != b"\0" * 8:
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
        path = os.path.join(out_dir, name)
        with open(path, "wb") as f:
            f.write(new)
        # Sign runs it again, but one it refuses would come back every run.
        check = os.path.join(os.path.dirname(__file__), "check-tarball.py")
        if subprocess.run([sys.executable, "-I", check, path]).returncode != 0:
            print(f"::warning::skip {name}: check-tarball.py refuses it, add it to the list")
            os.remove(path)
            continue
        done.append(a)
        print(f"repacked {name}")
    with open(os.path.join(out_dir, "list.json"), "w") as f:
        json.dump(done, f)
    set_output("count", len(done))


def replace(out_dir):
    with open(os.path.join(out_dir, "list.json")) as f:
        done = json.load(f)
    failed = 0
    for a in done:
        name = a["name"]
        path = os.path.join(out_dir, name)
        sig = path + ".sig"
        if not os.path.exists(sig):
            print(f"::error::skip {name}: check-tarball.py refused it")
            failed += 1
            continue
        with open(path, "rb") as f, open(sig, "rb") as g:
            if not verified(f.read(), g.read(), name):
                print(f"::error::skip {name}: the new signature does not verify")
                failed += 1
                continue
        # The new pair goes up under other names first, so that a failed
        # upload leaves the old pair alone.
        new = upload(a["release_id"], path, name + TEMP)
        new_sig = upload(a["release_id"], sig, name + ".sig" + TEMP)
        if DRY_RUN:
            print(f"dry run: swap {name}")
            continue
        # GitHub may store an upload under another name, which prune would
        # not find: never delete the old pair then.
        if (new["name"], new_sig["name"]) != (name + TEMP, name + ".sig" + TEMP):
            print(f"::error::{name}'s new pair was stored as {new['name']}, {new_sig['name']}")
            delete(new["id"])
            delete(new_sig["id"])
            return 1
        rel = request("GET", f"{API}/repos/{REPO}/releases/{a['release_id']}")
        swap({x["name"]: x for x in rel["assets"]}, name, new["id"], new_sig["id"])
        print(f"replaced {name}")
    return 1 if failed else 0


def main():
    cmd, *args = sys.argv[1:]
    if cmd == "prune":
        prune(*args)
    elif cmd == "pick":
        pick(int(args[0]), *args[1:])
    elif cmd == "repack":
        repack(*args)
    elif cmd == "replace":
        return replace(*args)
    else:
        sys.exit(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main())
