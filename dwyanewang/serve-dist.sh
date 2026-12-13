#!/usr/bin/env bash
set -euo pipefail
exec python3 -B "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")/serve_dist.py" "$@"
