#!/usr/bin/env bash
# Restore data/nvda.csv (the version pinned by data/nvda.csv.dvc) on a fresh clone.
# The CSV is not in Git: the DVC cache is published as asset dvc-cache.tar.gz on the
# private GitHub Release "data-cache" (collaborators can download it).
# Uses `dvc checkout` when DVC is installed, else copies by md5 and verifies it.
set -euo pipefail
cd "$(dirname "$0")/.."
md5=$(awk '/md5:/{print $NF; exit}' data/nvda.csv.dvc)
if [ ! -f ".dvc/cache/files/md5/${md5:0:2}/${md5:2}" ]; then
  tmp=$(mktemp -d)
  gh release download data-cache -p dvc-cache.tar.gz -D "$tmp"
  mkdir -p .dvc/cache
  tar -xzf "$tmp/dvc-cache.tar.gz" -C .dvc/cache
  rm -r "$tmp"
fi
if command -v dvc >/dev/null; then
  dvc checkout data/nvda.csv
else
  cp ".dvc/cache/files/md5/${md5:0:2}/${md5:2}" data/nvda.csv
fi
echo "$md5  data/nvda.csv" | md5sum -c -
