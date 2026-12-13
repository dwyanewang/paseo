import { createHash } from "node:crypto";
import {
  createReadStream,
  existsSync,
  lstatSync,
  mkdirSync,
  readFileSync,
  readlinkSync,
  readdirSync,
  statSync,
} from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { atomicWrite, command, ControlError, repository } from "./control-runtime.mjs";

const sha = /^[0-9a-f]{40}$/;
const digest = /^[0-9a-f]{64}$/;
const version = /^[0-9A-Za-z][0-9A-Za-z.+_-]*$/;
const levels = new Set(["server-build", "readiness"]);
const stampFields = {
  version: /^1$/,
  validation_level: /^(server-build|readiness)$/,
  head: sha,
  tree: sha,
  node_version: version,
  npm_version: version,
  toolchain_sha256: digest,
  dependencies_sha256: digest,
  outputs_sha256: digest,
};
const prefix = "paseo_build_stamp_";
const outputDirectories = ["highlight", "relay", "protocol", "client", "server", "cli"].map(
  (name) => `packages/${name}/dist`,
);

function need(condition, message, status = 1) {
  if (!condition) throw new ControlError(message, status);
}
function byteOrder(left, right) {
  return Buffer.compare(Buffer.from(left), Buffer.from(right));
}
function nonempty(file) {
  return existsSync(file) && statSync(file).size > 0;
}
function runtimeVersion(root, program) {
  const value = command(root, program, ["--version"]).stdout.trim();
  need(version.test(value), `invalid ${program} runtime version`);
  return value;
}

export async function hashInventory(root, files) {
  need(files.length > 0, "inventory has no paths");
  const inventory = createHash("sha256");
  for (const relative of files) {
    const absolute = path.join(root, relative),
      stat = lstatSync(absolute),
      entry = createHash("sha256");
    let type;
    if (stat.isSymbolicLink()) {
      type = "symlink";
      let target = readlinkSync(absolute, { encoding: "buffer" });
      // v1's shell readlink strips trailing LF; preserve existing stamp identity.
      while (target.at(-1) === 10) target = target.subarray(0, -1);
      entry.update(target);
    } else {
      need(stat.isFile(), `Not a file or symlink: ${relative}`);
      type = "file";
      for await (const chunk of createReadStream(absolute)) entry.update(chunk);
    }
    inventory.update(
      `${relative}\0${type}\0${(stat.mode & 0o7777).toString(8)}\0${entry.digest("hex")}\0`,
    );
  }
  return inventory.digest("hex");
}

export async function hashToolchain({ root, nodeVersion, npmVersion }) {
  for (const relative of [".mise.toml", ".tool-versions"])
    need(
      existsSync(path.join(root, relative)) && statSync(path.join(root, relative)).isFile(),
      `missing ${relative}`,
    );
  const pinned = await hashInventory(root, [".mise.toml", ".tool-versions"]);
  return createHash("sha256")
    .update(`pinned-inputs\0${pinned}\0node\0${nodeVersion}\0npm\0${npmVersion}\0`)
    .digest("hex");
}

export async function hashDependencyInputs(root) {
  for (const relative of ["package.json", "package-lock.json", "scripts/postinstall-patches.mjs"])
    need(
      existsSync(path.join(root, relative)) && statSync(path.join(root, relative)).isFile(),
      `missing ${relative}`,
    );
  const files = command(root, "git", [
    "ls-files",
    "-z",
    "--",
    "package.json",
    "package-lock.json",
    ":(glob)**/package.json",
    ":(glob)**/package-lock.json",
    ":(glob)patches/**",
    "scripts/postinstall-patches.mjs",
  ])
    .stdout.split("\0")
    .filter(Boolean);
  return hashInventory(root, files);
}

function outputFiles(root, relative) {
  if (lstatSync(path.join(root, relative)).isSymbolicLink()) return [relative];
  const files = [];
  for (const entry of readdirSync(path.join(root, relative), { withFileTypes: true })) {
    const file = `${relative}/${entry.name}`;
    if (entry.isDirectory()) files.push(...outputFiles(root, file));
    else if (entry.isFile() || entry.isSymbolicLink()) files.push(file);
  }
  return files;
}

export async function hashOutputs(root) {
  for (const relative of [
    "packages/server/dist/server/server/exports.js",
    "packages/cli/dist/index.js",
  ])
    need(nonempty(path.join(root, relative)), `missing or empty ${relative}`);
  const protocol = path.join(root, "packages/protocol/dist");
  need(lstatSync(protocol).isDirectory(), "protocol JavaScript output is missing");
  need(
    readdirSync(protocol, { withFileTypes: true }).some(
      (entry) =>
        entry.isFile() && entry.name.endsWith(".js") && nonempty(path.join(protocol, entry.name)),
    ),
    "protocol JavaScript output is missing",
  );
  const files = [];
  for (const directory of outputDirectories) {
    need(
      statSync(path.join(root, directory)).isDirectory(),
      `missing output directory: ${directory}`,
    );
    const entries = outputFiles(root, directory).sort(byteOrder);
    need(entries.length > 0, `empty output directory: ${directory}`);
    files.push(...entries);
  }
  return hashInventory(root, files);
}

export async function writeStamp({ root, file, level, ref = "HEAD" }) {
  need(levels.has(level), "invalid stamp validation level", 2);
  const repo = repository(root),
    head = repo.tip(`${ref}^{commit}`),
    tree = repo.tip(`${ref}^{tree}`);
  need(sha.test(head) && sha.test(tree), "invalid stamp identity");
  const nodeVersion = runtimeVersion(root, "node"),
    npmVersion = runtimeVersion(root, "npm");
  const values = {
    version: "1",
    validation_level: level,
    head,
    tree,
    node_version: nodeVersion,
    npm_version: npmVersion,
    toolchain_sha256: await hashToolchain({ root, nodeVersion, npmVersion }),
    dependencies_sha256: await hashDependencyInputs(root),
    outputs_sha256: await hashOutputs(root),
  };
  let existing;
  try {
    existing = lstatSync(file);
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
  }
  if (existing)
    need(
      !existing.isSymbolicLink() && !existing.isDirectory(),
      "stamp destination is a symlink or directory",
    );
  atomicWrite(
    file,
    Object.entries(values)
      .map(([key, value]) => `${prefix}${key}=${value}\n`)
      .join(""),
  );
}

function readStamp(file) {
  const rows = readFileSync(file, "utf8").replace(/\n$/, "").split("\n"),
    values = {};
  for (const row of rows) {
    const index = row.indexOf("="),
      name = row.slice(0, index),
      key = name.slice(prefix.length),
      value = row.slice(index + 1);
    if (
      index < 0 ||
      !name.startsWith(prefix) ||
      !Object.hasOwn(stampFields, key) ||
      Object.hasOwn(values, key)
    )
      return null;
    values[key] = value;
  }
  return Object.entries(stampFields).every(([key, pattern]) => pattern.test(values[key] || ""))
    ? values
    : null;
}

export async function verifyStamp({ root, file, identity, required, ref = "HEAD" }) {
  need(
    ["exact-head", "tree"].includes(identity) && levels.has(required),
    "invalid stamp verification arguments",
    2,
  );
  const miss = (reason) => ({ matched: false, reason });
  if (!existsSync(file) || !lstatSync(file).isFile() || lstatSync(file).isSymbolicLink())
    return miss("missing");
  const values = readStamp(file);
  if (!values) return miss("malformed");
  if (required === "readiness" && values.validation_level !== "readiness")
    return miss("validation-level");
  const repo = repository(root),
    head = repo.tip(`${ref}^{commit}`),
    tree = repo.tip(`${ref}^{tree}`);
  if (!sha.test(head) || !sha.test(tree)) return miss("identity");
  if (identity === "exact-head" && values.head !== head) return miss("head");
  if (values.tree !== tree) return miss("tree");
  let nodeVersion, npmVersion;
  try {
    nodeVersion = runtimeVersion(root, "node");
    npmVersion = runtimeVersion(root, "npm");
  } catch {
    return miss("toolchain-runtime");
  }
  const checks = [
    [
      "toolchain-inputs",
      values.node_version === nodeVersion && values.npm_version === npmVersion,
      "toolchain_sha256",
      () => hashToolchain({ root, nodeVersion, npmVersion }),
    ],
    ["dependency-inputs", true, "dependencies_sha256", () => hashDependencyInputs(root)],
    ["dist-outputs", true, "outputs_sha256", () => hashOutputs(root)],
  ];
  for (const [reason, prerequisite, key, calculate] of checks) {
    if (!prerequisite) return miss("toolchain-runtime");
    try {
      if (values[key] !== (await calculate())) return miss(reason);
    } catch {
      return miss(reason);
    }
  }
  return { matched: true, reason: "" };
}

function writeState(file, fields) {
  const script = 'while (($#)); do printf "%s=%q\\n" "$1" "$2"; shift 2; done';
  const args = Object.entries(fields).flatMap(([key, value]) => [key, String(value)]);
  const encoded = command(undefined, "bash", ["-c", script, "build-state-writer", ...args]).stdout;
  atomicWrite(file, encoded);
}

function rawFields(file) {
  const fields = {};
  if (!existsSync(file)) return fields;
  for (const row of readFileSync(file, "utf8").split("\n")) {
    const index = row.indexOf("=");
    if (index < 0) continue;
    const key = row.slice(0, index),
      value = row.slice(index + 1);
    fields[key] = Object.hasOwn(fields, key) ? `${fields[key]}\n${value}` : value;
  }
  return fields;
}
const seconds = () => Math.floor(Date.now() / 1000);

export function pidStartTicks(pid) {
  need(/^[0-9]+$/.test(String(pid)), "invalid PID");
  const stat = readFileSync(`/proc/${pid}/stat`, "utf8");
  return stat
    .slice(stat.lastIndexOf(") ") + 2)
    .trim()
    .split(/\s+/)[19];
}

export function artifactRunState(runDir) {
  const result = rawFields(path.join(runDir, "result.env"));
  const terminal = path.join(runDir, "exit-status");
  if (existsSync(terminal)) {
    const exit = readFileSync(terminal, "utf8").replace(/\n+$/, "");
    if (
      exit === "0" &&
      result.paseo_artifact_build_status === "ready" &&
      result.paseo_artifact_build_run_dir === runDir
    )
      return { state: "ready", status: 0 };
    if (/^[0-9]+$/.test(exit) && exit !== "0") return { state: "failed", status: 1 };
  }
  const pid = rawFields(path.join(runDir, "pid.env"));
  try {
    if (
      pidStartTicks(pid.paseo_artifact_pid) === pid.paseo_artifact_pid_start_ticks &&
      readFileSync(`/proc/${pid.paseo_artifact_pid}/cmdline`, "utf8")
        .replaceAll("\0", " ")
        .includes(pid.paseo_artifact_pid_command || "")
    )
      return { state: "running", status: 3 };
  } catch (error) {
    if (!(error instanceof ControlError) && !["ENOENT", "EACCES", "ESRCH"].includes(error.code))
      throw error;
  }
  const launch = rawFields(path.join(runDir, "launch.env"));
  const at = launch.paseo_artifact_launch_prepared_at,
    timeout = launch.paseo_artifact_launch_timeout_seconds;
  const active =
    launch.paseo_artifact_launch_status === "starting" ||
    launch.paseo_artifact_launch_status === "running";
  if (
    active &&
    /^[0-9]+$/.test(at) &&
    /^[0-9]+$/.test(timeout) &&
    seconds() <= Number(at) + Number(timeout)
  )
    return { state: "starting", status: 4 };
  return { state: "abandoned", status: 2 };
}

export function prepareArtifactRunDir(runDir, timeout = 30) {
  need(
    path.isAbsolute(runDir) && /^[0-9]+$/.test(String(timeout)) && Number(timeout) >= 1,
    "build-paseo launch: run directory must be absolute and timeout positive",
    2,
  );
  need(!existsSync(runDir), `build-paseo launch: run directory already exists: ${runDir}`);
  mkdirSync(path.dirname(runDir), { recursive: true });
  mkdirSync(runDir);
  writeState(path.join(runDir, "launch.env"), {
    paseo_artifact_launch_status: "starting",
    paseo_artifact_launch_prepared_at: seconds(),
    paseo_artifact_launch_timeout_seconds: timeout,
  });
}

export async function waitForArtifactRun({ runDir, interval = 20, startTimeout = 30 }) {
  need(
    path.isAbsolute(runDir) &&
      /^[0-9]+$/.test(String(interval)) &&
      interval >= 1 &&
      /^[0-9]+$/.test(String(startTimeout)) &&
      startTimeout >= 1,
    "invalid artifact wait arguments",
    2,
  );
  const deadline = seconds() + Number(startTimeout);
  let previous,
    lastReport = seconds();
  while (true) {
    const current = existsSync(runDir)
      ? artifactRunState(runDir)
      : { state: "abandoned", status: 2 };
    if (
      current.state === "abandoned" &&
      seconds() <= deadline &&
      !existsSync(path.join(runDir, "pid.env")) &&
      !existsSync(path.join(runDir, "exit-status"))
    )
      current.state = "starting";
    if (current.state !== previous || seconds() - lastReport >= 600) {
      console.log(
        `build-paseo wait: ${current.state === previous ? "still " : ""}${current.state} (${runDir})`,
      );
      previous = current.state;
      lastReport = seconds();
    }
    if (["ready", "failed", "abandoned"].includes(current.state)) return current.status;
    await new Promise((resolve) => setTimeout(resolve, Number(interval) * 1000));
  }
}

export function markHeartbeatCleaned(runDir) {
  const file = path.join(runDir, "heartbeat.env");
  if (!existsSync(file) || lstatSync(file).isSymbolicLink()) return;
  const fields = rawFields(file),
    id = fields.paseo_artifact_heartbeat_id;
  if (!id || fields.paseo_artifact_heartbeat_status !== "created") return;
  writeState(file, {
    paseo_artifact_heartbeat_id: id,
    paseo_artifact_heartbeat_status: "cleaned",
    paseo_artifact_heartbeat_cleaned: "1",
    paseo_artifact_heartbeat_cleaned_at: seconds(),
  });
}

function visibleEntries(directory) {
  return readdirSync(directory, { withFileTypes: true })
    .filter((entry) => !entry.name.startsWith("."))
    .sort((a, b) => byteOrder(a.name, b.name));
}
function directoryOrLink(file) {
  return lstatSync(file).isSymbolicLink() || statSync(file).isDirectory();
}
function moduleInfo(file, kind) {
  need(
    existsSync(file) && statSync(file).isFile(),
    "package.json is missing and no expo-module.config.json exists",
  );
  const value = JSON.parse(readFileSync(file, "utf8"));
  need(value && typeof value === "object" && !Array.isArray(value), `${kind} is not an object`);
  if (kind !== "package.json") return "local module config=expo-module.config.json";
  return `name=${typeof value.name === "string" ? value.name : "<unnamed>"} version=${typeof value.version === "string" ? value.version : "<unknown>"}`;
}
export function checkExpoModules(root) {
  const modules = path.join(root, "packages/app/modules");
  if (!existsSync(modules)) return;
  const config = [
    "app.json",
    "app.config.js",
    "app.config.cjs",
    "app.config.ts",
    "package.json",
  ].map((file) => path.join(root, "packages/app", file));
  need(
    command(root, "rg", ["-n", "--no-messages", "nativeModulesDir", ...config], {
      allowFailure: true,
    }).status !== 0,
    "Expo module preflight: nativeModulesDir is configured; update the preflight rules before building.",
  );
  const candidates = [];
  for (const entry of visibleEntries(modules)) {
    const file = path.join(modules, entry.name);
    if (entry.name.startsWith("@") && existsSync(file) && statSync(file).isDirectory())
      candidates.push(...visibleEntries(file).map((child) => path.join(file, child.name)));
    else candidates.push(file);
  }
  let failed = false;
  for (const candidate of candidates) {
    if (!directoryOrLink(candidate)) continue;
    const relative = path.relative(root, candidate),
      packageFile = path.join(candidate, "package.json");
    const tracked = command(root, "git", ["ls-files", "--", relative, `${relative}/`], {
      allowFailure: true,
    }).stdout.trim();
    const ignored = command(root, "git", ["check-ignore", "-v", "--", relative, packageFile], {
      allowFailure: true,
    }).stdout.trim();
    const kind =
      existsSync(packageFile) && statSync(packageFile).isFile()
        ? "package.json"
        : "expo-module.config.json";
    const file = path.join(candidate, kind);
    let info;
    try {
      info = moduleInfo(file, kind);
    } catch (error) {
      console.error(
        `Expo module preflight: invalid module ${relative}: ${kind} cannot be parsed (${error.message})`,
      );
      failed = true;
    }
    if (info && tracked) {
      console.log(`Expo module preflight: OK ${relative} (${info})`);
      continue;
    }
    if (info) {
      console.error(
        `Expo module preflight: rejected untracked/ignored module ${relative} (${info})`,
      );
      failed = true;
    }
    console.error(
      `  git-tracked: ${tracked || "no"}\n  git-ignored: ${ignored || "no"}\n  isolate the stale directory manually; the preflight never deletes or moves modules.`,
    );
  }
  need(!failed, "Expo module preflight failed; no old artifacts were deleted");
}

async function cli() {
  const [action, root, ...args] = process.argv.slice(2);
  need(root, "build-state requires a root", 2);
  if (action === "inventory") {
    const input = readFileSync(0, "utf8");
    need(input.endsWith("\0"), "Unterminated inventory path list");
    console.log(await hashInventory(root, input.slice(0, -1).split("\0")));
  } else if (action === "toolchain")
    console.log(await hashToolchain({ root, nodeVersion: args[0], npmVersion: args[1] }));
  else if (action === "dependencies") console.log(await hashDependencyInputs(root));
  else if (action === "outputs") console.log(await hashOutputs(root));
  else if (action === "modules") checkExpoModules(root);
  else if (action === "pid") console.log(pidStartTicks(root));
  else if (action === "prepare") prepareArtifactRunDir(root, args[0] || 30);
  else if (action === "run-state") {
    const result = artifactRunState(root);
    console.log(result.state);
    process.exitCode = result.status;
  } else if (action === "wait")
    process.exitCode = await waitForArtifactRun({
      runDir: root,
      interval: args[0] || 20,
      startTimeout: args[1] || 30,
    });
  else if (action === "heartbeat") markHeartbeatCleaned(root);
  else if (action === "write")
    await writeStamp({ root, file: args[0], level: args[1], ref: args[2] });
  else if (action === "verify") {
    const result = await verifyStamp({
      root,
      file: args[0],
      identity: args[1],
      required: args[2],
      ref: args[3],
    });
    if (!result.matched) {
      console.log(result.reason);
      process.exitCode = 1;
    }
  } else throw new ControlError(`unknown build-state command: ${action}`, 2);
}
if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  cli().catch((error) => {
    console.error(error.message);
    process.exitCode = error.status || 1;
  });
}
