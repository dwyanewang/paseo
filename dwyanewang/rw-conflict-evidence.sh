#!/usr/bin/env bash
# Sourceable entry points for preserved shell callers.
_paseo_conflict_evidence_python="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/rw_conflict_evidence.py"
_paseo_conflict_evidence() {
  python3 -B "$_paseo_conflict_evidence_python" "$@"
}
paseo_blob_is_supported_text() { _paseo_conflict_evidence text "$@"; }
paseo_conflict_upstream_commits() { _paseo_conflict_evidence upstream "$@"; }
paseo_patch_targets_from_blob() { _paseo_conflict_evidence targets "$@"; }
paseo_patch_changes_from_blob_target() { _paseo_conflict_evidence changes "$@"; }
paseo_validate_add_add_patch_resolution() { _paseo_conflict_evidence validate-patch "$@"; }
