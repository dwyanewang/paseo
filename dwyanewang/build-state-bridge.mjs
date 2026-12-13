import { readFileSync } from "node:fs";
import * as state from "./build-state.mjs";

try {
  const { method, args } = JSON.parse(readFileSync(0, "utf8"));
  if (
    !["hashToolchain", "hashDependencyInputs", "hashOutputs", "verifyStamp", "writeStamp"].includes(
      method,
    )
  ) {
    throw new Error(`Unknown build state method: ${method}`);
  }
  const result = await state[method](args);
  process.stdout.write(JSON.stringify(result ?? null));
} catch (error) {
  console.error(error.message);
  process.exitCode = error.status || 1;
}
