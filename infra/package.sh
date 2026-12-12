#!/usr/bin/env bash
# Build the Lambda package: pinned dependencies (hashes checked) and src/bmk, into the folder given.
# PACKAGE_PLATFORM=native builds for this machine instead of Lambda, to try the package locally.
set -euo pipefail
out=${1:?usage: infra/package.sh <folder>}
root=$(cd "$(dirname "$0")/.." && pwd)

target=(--python-version 3.13 --implementation cp --platform manylinux_2_28_aarch64 --platform manylinux2014_aarch64)
if [ "${PACKAGE_PLATFORM:-lambda}" = native ]; then target=(); fi

rm -rf "$out"
mkdir -p "$out"
"${PYTHON:-python3}" -m pip install --quiet --disable-pip-version-check --require-hashes --only-binary=:all: \
  ${target[@]+"${target[@]}"} --target "$out" -r "$root/infra/requirements.lock"
cp -R "$root/src/bmk" "$out/bmk"
find "$out" -name __pycache__ -type d -prune -exec rm -rf {} +
