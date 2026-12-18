import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { test } from "vitest";

const contracts = [
  "runs the unchanged source preflight and rw-main no-op as one command",
  "records a readiness build stamp after rebuilding rw-main",
  "refuses preflight while the shared build lock is held and preserves the old state",
  "resumes after remote publication without rebuilding or pushing the candidate again",
  "detects remote publication completed before its progress record and does not push twice",
  "resumes after local refs move before publication progress is written",
  "retains a published operation until the caller persists ready state",
  "missing run-id fails before syncing, creating a request, or deleting ready state",
  "recording a review result succeeds without rebuilding or accepting the manifest",
  "recording a review requires an existing frozen run before changing state",
  "propagates semantic-review status before rebuilding rw-main",
  "one request accepts and rebuilds its frozen main after another worktree fetches newer upstream",
  "no-fetch refuses an absent snapshot and removes old readiness without fetching",
  "an empty snapshot fails with an actionable error and preserves request history",
  "a rebased overlay cannot smuggle later upstream into a frozen request; explicit refresh requires new review",
  "failed readiness keeps stage logs and the real exit code, but not a ready state or moved product refs",
  "pins a short upstream commit through review and rebuild while retaining base and overlay changes",
  "refreshes to an explicit full commit in a checked-out main worktree and protects the snapshot",
  "rejects malformed, missing, ambiguous, non-commit and non-upstream pins without publishing",
  "refuses to rewind origin/main before moving the local mirror",
];
const harness = fileURLToPath(new URL("./test-support/prepare_contracts.py", import.meta.url));
for (const [index, name] of contracts.entries()) {
  test(name, { timeout: 45_000 }, () => {
    const result = spawnSync("python3", ["-B", harness, String(index)], {
      encoding: "utf8",
      timeout: 45_000,
      maxBuffer: 8 * 1024 * 1024,
      env: { ...process.env, PYTHONOPTIMIZE: "" },
    });
    assert.equal(
      result.status,
      0,
      `${result.error?.message || ""}\n${result.stdout}\n${result.stderr}`,
    );
  });
}
