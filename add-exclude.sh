#!/bin/bash
set -euxo pipefail

if [ $# != 1 ]; then
    echo "Usage: $0 /path/to/trigger/branch"
    exit 1
fi

cd "$1"

exclude="$(date +'%y-%m-%d')"
echo "${CRATE} ${VERSION}" >>"$exclude"
git add "$exclude"

# This version failed on a compile error in its own source or has no binaries,
# see cronjob_scripts/root_crate_error.py, or the Sign job rejected its tarball,
# see .github/scripts/check-tarball.py. Either way it never builds, so never
# build it again. The reason tells the cronjob whether that goes for the other
# targets too.
if [ -n "${UNBUILDABLE:-}" ]; then
    echo "${CRATE} ${VERSION} ${UNBUILDABLE}" >>unbuildable
    git add unbuildable
fi

git --no-pager diff HEAD

git config user.email "alsuren+quickinstall@gmail.com"
git config user.name "build-package.yml:add-exclude.sh"

git commit -m "Generates/Updates \"$exclude\""

exec git push origin "trigger/$TARGET_ARCH"
