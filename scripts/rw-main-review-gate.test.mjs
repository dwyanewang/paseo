import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { test } from "vitest";

const harness = fileURLToPath(new URL("./test-support/review_cases.py", import.meta.url));
const cases = JSON.parse(
  execFileSync("python3", ["-B", harness, "--list"], {
    encoding: "utf8",
    env: { ...process.env, PYTHONOPTIMIZE: "" },
  }),
);

for (const name of cases)
  test(name, { timeout: 95_000 }, () => {
    const result = spawnSync("python3", ["-B", harness, name], {
      encoding: "utf8",
      env: { ...process.env, PYTHONOPTIMIZE: "" },
      timeout: 90_000,
      maxBuffer: 64 * 1024 * 1024,
    });
    assert.equal(
      result.status,
      0,
      `${result.error?.message || ""}\n${result.stdout}\n${result.stderr}`,
    );
  });
