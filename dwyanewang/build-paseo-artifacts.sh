#!/usr/bin/env bash
set -Eeuo pipefail
exec python3 -B "$(dirname -- "${BASH_SOURCE[0]}")/build-paseo-artifacts.py" build-paseo-artifacts.sh "$@"
