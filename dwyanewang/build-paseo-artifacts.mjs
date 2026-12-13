import { readFileSync } from "node:fs";
import { ControlError } from "./control-runtime.mjs";
import { checkExpoModules, pidStartTicks, verifyStamp, writeStamp } from "./build-state.mjs";

// Share build stamp identity and Expo preflight with the lifecycle tools.
const [action, file] = process.argv.slice(2);
try {
  let result;
  if (action === "pid") result = pidStartTicks(file);
  else if (action === "modules") checkExpoModules(file);
  else {
    const options = JSON.parse(readFileSync(0, "utf8"));
    if (action === "verify-stamp") result = await verifyStamp(options);
    else if (action === "write-stamp") await writeStamp(options);
    else throw new ControlError(`Unknown artifact bridge operation: ${action}`, 2);
  }
  if (result !== undefined) console.log(JSON.stringify(result));
} catch (error) {
  console.error(error.message);
  process.exitCode = error instanceof ControlError ? error.status : 1;
}
