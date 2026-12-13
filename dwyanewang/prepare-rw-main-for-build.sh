#!/usr/bin/env bash
set -euo pipefail
exec python3 -B "$(dirname -- "${BASH_SOURCE[0]}")/prepare_rw_main_for_build.py" "$@"
