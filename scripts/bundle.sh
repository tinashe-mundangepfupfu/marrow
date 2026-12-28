#!/bin/sh
# Render without mutating tracked files, even for caller-supplied image overrides.
set -eu
cd "$(dirname "$0")/.."
exec python3 scripts/bundle.py "$@"
