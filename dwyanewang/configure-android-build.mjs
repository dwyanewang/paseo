import { existsSync, readFileSync, realpathSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";

function need(condition, message, status = 1) {
  if (!condition) throw Object.assign(new Error(message), { status });
}
function usage() {
  console.log(
    "Usage: configure-android-build.sh --build-root PATH [--metro-workers 1..32] [--hermes-profile local-balanced|production]",
  );
}
function argumentsForBuild() {
  const values = { "--metro-workers": "8", "--hermes-profile": "local-balanced" };
  const args = process.argv.slice(2);
  for (let index = 0; index < args.length; index += 2) {
    const flag = args[index];
    if (["--help", "-h"].includes(flag)) return null;
    need(
      ["--build-root", "--metro-workers", "--hermes-profile"].includes(flag),
      `Unknown argument: ${flag}`,
      2,
    );
    need(index + 1 < args.length, `missing value for ${flag}`);
    need(flag !== "--build-root" || !values[flag], "--build-root may only be specified once");
    values[flag] = args[index + 1];
  }
  need(values["--build-root"], "--build-root is required.", 2);
  const workers = values["--metro-workers"];
  need(/^[0-9]+$/.test(workers), `Metro worker count must be an integer: ${workers}`);
  need(
    Number(workers) >= 1 && Number(workers) <= 32,
    `Metro worker count must be in 1..32: ${workers}`,
  );
  const profile = values["--hermes-profile"];
  need(
    ["local-balanced", "production"].includes(profile),
    `Hermes profile must be local-balanced or production: ${profile}`,
  );
  return { root: realpathSync(values["--build-root"]), workers: Number(workers), profile };
}

function configureAssignment(source, name, desired, anchor) {
  const starts = [...source.matchAll(new RegExp(`^[ \\t]*${name}\\s*=`, "gm"))];
  need(
    starts.length <= 1,
    `expected at most one active ${name} assignment, found ${starts.length}`,
  );
  const line = new RegExp(`^([ \\t]*)${name}\\s*=\\s*\\[[^\\r\\n]*\\][ \\t]*$`, "gm");
  const assignment = (indent) => `${indent}${name} = ${desired}`;
  let next;
  if (starts.length) {
    const lines = [...source.matchAll(line)];
    need(
      lines.length === 1 && lines[0].index === starts[0].index,
      `${name} uses an unsupported multi-line or computed assignment`,
    );
    next = source.replace(line, (_match, indent) => assignment(indent));
  } else {
    need(
      [...source.matchAll(anchor)].length === 1,
      `expected one ${name === "extraPackagerArgs" ? "Expo export:embed bundleCommand" : "extraPackagerArgs assignment before adding hermesFlags"}`,
    );
    const eol = source.includes("\r\n") ? "\r\n" : "\n";
    next = source.replace(anchor, (match, indent) => `${match}${eol}${assignment(indent)}`);
  }
  const configured = [...next.matchAll(line)];
  need(
    configured.length === 1 && configured[0][0].trim() === assignment(""),
    `failed to configure ${name}`,
  );
  return next;
}

async function configure() {
  const options = argumentsForBuild();
  if (!options) return usage();
  const { root, workers, profile } = options;
  const gradle = path.join(root, "packages/app/android/app/build.gradle");
  const resolver = path.join(root, "node_modules/@expo/cli/build/src/utils/resolveArgs.js");
  const bundleTask = path.join(
    root,
    "node_modules/@react-native/gradle-plugin/react-native-gradle-plugin/src/main/kotlin/com/facebook/react/tasks/BundleHermesCTask.kt",
  );
  for (const [file, message] of [
    [gradle, "generated app/build.gradle is missing; run Expo prebuild first"],
    [resolver, "Expo CLI argument resolver is missing"],
    [bundleTask, "React Native bundle task source is missing"],
  ])
    need(existsSync(file), `${message}: ${file}`);
  // Expo resolves duplicate boolean flags from right to left. RN must append the override last.
  const require = createRequire(import.meta.url);
  const { resolveCustomBooleanArgsAsync } = require(resolver);
  const parsed = await resolveCustomBooleanArgsAsync(
    ["--reset-cache", "--reset-cache", "false"],
    {},
    { "--reset-cache": Boolean },
  );
  need(
    parsed.args["--reset-cache"] === false,
    "installed Expo CLI no longer lets the later false value override --reset-cache",
  );
  const task = readFileSync(bundleTask, "utf8");
  const reset = task.indexOf('add("--reset-cache")'),
    extra = task.indexOf("addAll(extraPackagerArgs.get())");
  need(extra >= 0, "React Native bundle task no longer appends extraPackagerArgs");
  need(
    reset < 0 || extra > reset,
    "React Native now appends extraPackagerArgs before --reset-cache; override would be ineffective",
  );
  const source = readFileSync(gradle, "utf8");
  let next = configureAssignment(
    source,
    "extraPackagerArgs",
    `["--reset-cache", "false", "--max-workers", "${workers}"]`,
    /^([ \t]*)bundleCommand\s*=\s*["']export:embed["'][ \t]*$/gm,
  );
  next = configureAssignment(
    next,
    "hermesFlags",
    profile === "local-balanced" ? '["-O"]' : '["-O", "-output-source-map"]',
    /^([ \t]*)extraPackagerArgs\s*=\s*\[[^\r\n]*\][ \t]*$/gm,
  );
  if (next !== source) writeFileSync(gradle, next);
  console.log(
    `✅ Android build ${next === source ? "already configured" : "configured"}: Metro cache kept, workers=${workers}; Hermes=${profile}`,
  );
}
configure().catch((error) => {
  console.error(`configure-android-build: ${error.message}`);
  process.exitCode = error.status || 1;
});
