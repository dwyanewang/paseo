#!/usr/bin/env bash

# Shared state primitives for the build-paseo control scripts. Source this file;
# it intentionally does not change the caller's shell options.


paseo_build_stage() {
  local message
  printf -v message '[%s] attempt=%s %s' "$(date '+%Y-%m-%d %H:%M:%S %z')" \
    "${PASEO_BUILD_ATTEMPT:-$$}" "$*"
  printf '%s\n' "$message"
  if [[ -n "${PASEO_BUILD_REQUEST_STAGE_LOG:-}" ]]; then
    printf '%s\n' "$message" >>"$PASEO_BUILD_REQUEST_STAGE_LOG"
  fi
}

# Keep the sourceable Bash interface; hashing and process state have one implementation.
_paseo_state_module=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/build-state.mjs

paseo_check_expo_modules() {
  (($# == 1)) || return 2
  node "$_paseo_state_module" modules "$1"
}

paseo_pid_start_ticks() {
  (($# == 1)) || return 2
  node "$_paseo_state_module" pid "$1"
}

paseo_prepare_artifact_run_dir() {
  (($# == 1 || $# == 2)) || return 2
  node "$_paseo_state_module" prepare "$1" "${2:-${PASEO_WAIT_START_TIMEOUT_SECONDS:-30}}"
}

paseo_artifact_run_state() {
  (($# == 1)) || return 2
  node "$_paseo_state_module" run-state "$1"
}

paseo_wait_for_artifact_run() {
  (($# >= 1 && $# <= 3)) || return 2
  node "$_paseo_state_module" wait "$1" "${2:-${PASEO_WAIT_INTERVAL_SECONDS:-20}}" \
    "${3:-${PASEO_WAIT_START_TIMEOUT_SECONDS:-30}}"
}

paseo_mark_artifact_heartbeat_cleaned() {
  (($# == 1)) || return 2
  node "$_paseo_state_module" heartbeat "$1"
}

# The owning agent deletes the heartbeat through MCP before recording confirmation.
paseo_cleanup_artifact_heartbeat() {
  (($# == 1)) || return 2
  [[ "${PASEO_ARTIFACT_HEARTBEAT_DELETE_CONFIRMED:-}" == 1 ]] || {
    printf '%s\n' 'build-paseo heartbeat cleanup: first delete the heartbeat through the owning agent MCP tool, then set PASEO_ARTIFACT_HEARTBEAT_DELETE_CONFIRMED=1.' >&2
    return 2
  }
  paseo_mark_artifact_heartbeat_cleaned "$1"
}

_paseo_build_stamp_hash_inventory() {
  (($# >= 2)) || return 1
  local root=$1 output
  shift
  output=$(set -o pipefail; printf '%s\0' "$@" | node "$_paseo_state_module" inventory "$root") || return 1
  [[ "$output" =~ ^[0-9a-f]{64}$ ]] || {
    printf '%s\n' 'build-paseo-state: invalid inventory digest from node.' >&2
    return 1
  }
  printf '%s\n' "$output"
}

_paseo_build_stamp_output_hash() {
  (($# == 1)) || return 1
  node "$_paseo_state_module" outputs "$1"
}

paseo_write_build_stamp() {
  (($# >= 3 && $# <= 4)) || return 2
  node "$_paseo_state_module" write "$@"
}

paseo_verify_build_stamp() {
  (($# >= 4 && $# <= 5)) || return 2
  local status=0
  PASEO_BUILD_STAMP_MISS_REASON=$(node "$_paseo_state_module" verify "$@") || status=$?
  return "$status"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  printf '%s\n' 'build-paseo-state.sh is a shell library and must be sourced.' >&2
  exit 2
fi
