#!/bin/sh
set -eu
root=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
cd "$root"
exec "${NEPTUNE_DEPLOY_PYTHON:-$root/.venv/bin/python}" -B -m tools.deploy "$@"
