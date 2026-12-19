#!/bin/sh
# Clones the project wiki to .wiki/ in the repository root, or updates the clone that is there.
# The wiki is the repository at origin's URL with ".wiki" before the ".git".
set -eu
cd "$(dirname "$0")/.."
if [ -d .wiki/.git ]; then
    git -C .wiki pull --quiet --ff-only
else
    origin=$(git remote get-url origin)
    git clone --quiet "${origin%.git}.wiki.git" .wiki
fi
