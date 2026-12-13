import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { test } from "vitest";

const harness = fileURLToPath(new URL("./test-support/artifact_cases.py", import.meta.url));
const env = { ...process.env, PYTHONOPTIMIZE: "" };
const cases = JSON.parse(
  execFileSync("python3", ["-B", harness, "--list"], { encoding: "utf8", env }),
);

for (const name of cases)
  test(name, { timeout: 35_000 }, () => {
    const result = spawnSync("python3", ["-B", harness, name], {
      encoding: "utf8",
      env,
      timeout: 30_000,
      maxBuffer: 64 * 1024 * 1024,
    });
    assert.equal(
      result.status,
      0,
      `${result.error?.message || ""}\n${result.stdout}\n${result.stderr}`,
    );
  });
