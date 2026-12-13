import { appendFileSync, existsSync, mkdirSync, writeFileSync } from "node:fs";
import { spawnSync } from "node:child_process";
import path from "node:path";

const [mode, version, ...args] = process.argv.slice(2);
const command = args.join(" ");
const root = process.env.PASEO_TEST_BUILD_ROOT || process.cwd();
function write(file, content) {
  const target = path.join(root, file);
  mkdirSync(path.dirname(target), { recursive: true });
  writeFileSync(target, content);
}
function log(variable, value) {
  if (process.env[variable]) appendFileSync(process.env[variable], `${value}\n`);
}
function apply(program, argv) {
  const result = spawnSync(program, argv, { cwd: root, stdio: "inherit" });
  if (result.status !== 0) process.exit(result.status || 1);
}
if (mode === "review") {
  log("NPM_CALL_LOG", command);
  log("NPM_CWD_CALL_LOG", `${process.cwd()}|${command}`);
  log(
    "NPM_LOCALE_CALL_LOG",
    `${process.env.LC_ALL || ""}|${process.env.LANG || ""}|${process.env.LANGUAGE || ""}|${command}`,
  );
} else if (mode === "artifact" || mode === "prepare")
  log("PASEO_TEST_COMMAND_LOG", `npm|${command}`);
if (command === "--version") {
  console.log((mode === "review" && process.env.PASEO_TEST_NPM_VERSION) || version);
  process.exit(0);
}
if (command === "config list --json" && mode !== "lifecycle" && mode !== "prepare") {
  console.log("{}");
  process.exit(0);
}
const exits = {
  "run typecheck": "PASEO_TEST_TYPECHECK_EXIT",
  "run typecheck --workspace=@getpaseo/app": "PASEO_TEST_APP_TYPECHECK_EXIT",
  "run lint": "PASEO_TEST_LINT_EXIT",
};
const failed =
  (mode === "review" &&
    (process.env[exits[command]] ||
      (args[0] === "exec" && process.env.PASEO_TEST_CAPABILITY_EXIT))) ||
  (mode === "prepare" && command === "run typecheck" && process.env.PASEO_TEST_TYPECHECK_EXIT);
if (failed) process.exit(Number(failed));
if (mode === "review" && args[0] === "exec" && process.env.PASEO_TEST_CAPABILITY_DIRTY === "1")
  appendFileSync(path.join(root, "seed.txt"), "test changed a tracked file\n");
const patch = "patches/example+1.0.0.patch";
if (mode === "lifecycle") {
  if (command === "install")
    mkdirSync(path.join(root, "node_modules/example"), { recursive: true });
  if (existsSync(path.join(root, patch))) {
    write("node_modules/example/android/build.gradle", "ndkVersion = old\n");
    write("node_modules/example/src/web.ts", "registry = old\n");
    apply("patch", ["--force", "--silent", "--strip=1", `--input=${patch}`]);
  }
  process.exit(0);
}
if (mode === "artifact" && command === "install" && existsSync(path.join(root, patch))) {
  if (existsSync(path.join(root, "node_modules/example"))) {
    console.error("npm fixture found a stale patched package before install");
    process.exit(23);
  }
  write("node_modules/example/value.txt", "old\n");
  apply("git", ["apply", patch]);
}
if (command.includes("build:terminal-webview"))
  write(
    "packages/app/src/terminal/webview/terminal-emulator-webview-html.ts",
    "export const html = 'generated';\n",
  );
const all = ["highlight", "relay", "protocol", "client", "server", "cli"];
const fullBuild =
  command === "run build:server" || (mode === "artifact" && command.includes("build:server"));
let workspaces = [];
if (fullBuild) workspaces = all;
else if (command === "run build:server-deps") workspaces = all.slice(0, 4);
for (const workspace of workspaces) write(`packages/${workspace}/dist/index.js`, `${workspace}\n`);
if (fullBuild || command.includes("--workspace=@getpaseo/server")) {
  if (mode !== "artifact") write("packages/server/dist/index.js", "server\n");
  write("packages/server/dist/server/server/exports.js", "server\n");
}
if (fullBuild || command.includes("--workspace=@getpaseo/cli"))
  write("packages/cli/dist/index.js", "cli\n");
if (mode === "artifact" && fullBuild) write("packages/protocol/dist/messages.js", "protocol\n");
