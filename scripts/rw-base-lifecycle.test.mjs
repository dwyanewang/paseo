import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { test } from "vitest";

const contracts = [
  "promotes multiple features and reconstructs traceable status",
  "writes a prepare-compatible ready state after a successful promotion",
  "run-bound lifecycle keeps the request main and writes its identity after upstream advances",
  "syncs the latest upstream main before writing lifecycle ready state",
  "checks standalone and run-bound overlay review coordinates before creating lifecycle worktrees",
  "keeps published parent and child operations when ready state writing fails, then resumes",
  "publication network failures preserve the operation and recommend continue instead of source repair",
  "reports direct rw-base commits and blocks lifecycle inference",
  "adopts a reviewed direct rw-base commit during feature maintenance",
  "rejects adoption refs that are not currently unmanaged on rw-base",
  "maintains multiple active features in one publication and rejects duplicate promotion",
  "requires frozen-main evidence for a maintenance feature conflict",
  "merges a newer main into rw-base without reviewing persistent features",
  "rejects an add/add patch resolution that drops one parent's targets",
  "auto-stages and accepts the semantic union of disjoint add/add patch targets",
  "refreshes upstream before continue and rejects a moved frozen main",
  "run-bound continue allows remote main to advance while preserving every frozen input",
  "rejects choosing one parent when add/add patches change different hunks of one target",
  "retires one feature by rebuilding from main and retained integrations",
  "retires another feature while retaining a maintenance merge with no tree changes",
  "retires another feature when main already contains the retained feature delta",
  "preserves refs on retirement replay conflicts and supports abort",
  "continues a retirement after the retained-feature conflict is resolved",
  "preserves parent and child operations across an rw-main overlay conflict and completes both",
  "requires aborting an active rw-main child before its lifecycle parent",
];
const harness = fileURLToPath(new URL("./test-support/lifecycle_contracts.py", import.meta.url));

for (const [index, title] of contracts.entries())
  test(title, { timeout: 45_000 }, () => {
    const result = spawnSync("python3", ["-B", harness, String(index)], {
      encoding: "utf8",
      timeout: 45_000,
      maxBuffer: 8 * 1024 * 1024,
      env: { ...process.env, PYTHONOPTIMIZE: "" },
    });
    assert.equal(result.status, 0, result.stdout + "\n" + result.stderr);
  });
