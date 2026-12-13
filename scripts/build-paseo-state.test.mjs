import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createHash } from "node:crypto";
import { chmodSync, mkdtempSync, rmSync, symlinkSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { fixtureTests } from "./test-support/suite-fixture.mjs";
import {
  shell,
  assertExit,
  fileEquals,
  git,
  matches,
  excludes,
  present,
  read,
  write,
} from "./test-support/build-control.mjs";

const helper = fileURLToPath(new URL("../dwyanewang/build-paseo-state.sh", import.meta.url));
const hash = (value) => createHash("sha256").update(value).digest("hex");
const test = fixtureTests(createFixture);
const inventoryTest = test.with({ inventory: true });

function createFixture({ inventory = false } = {}) {
  const root = mkdtempSync(path.join(tmpdir(), "paseo-state-"));
  const records = [];
  if (inventory) {
    for (const workspace of ["highlight", "relay", "protocol", "client", "server", "cli"]) {
      const directory = `packages/${workspace}/dist`;
      for (const name of [
        "git-remote.js",
        "git.js",
        "index.js",
        ...(workspace === "server" ? ["server/server/exports.js"] : []),
      ]) {
        const relative = `${directory}/${name}`,
          executable = name === "server/server/exports.js";
        const value = executable ? "server" : relative;
        write(root, relative, value);
        chmodSync(path.join(root, relative), executable ? 0o755 : 0o644);
        records.push([relative, "file", executable ? "755" : "644", hash(value)]);
      }
    }
  }
  return {
    root,
    expected: hash(records.map((entry) => `${entry.join("\0")}\0`).join("")),
    invoke(method, args = [], env = {}) {
      return shell('source "$1"; shift; "$@"', [helper, method, ...args], {
        env: { ...process.env, ...env },
        timeout: 30000,
      });
    },
    digest(env) {
      const result = this.invoke("_paseo_build_stamp_output_hash", [root], env);
      assertExit(result);
      return result.stdout.trim();
    },
  };
}

function terminal(root, status = 0) {
  write(
    root,
    "result.env",
    `paseo_artifact_build_status=ready\npaseo_artifact_build_run_dir=${root}\n`,
  );
  write(root, "exit-status", `${status}\n`);
}

function state(fixture, expected, status) {
  const result = fixture.invoke("paseo_artifact_run_state", [fixture.root]);
  assertExit(result, status);
  assert.equal(result.stdout.trim(), expected);
}

inventoryTest("dist digests use byte ordering regardless of the caller's locale", (fixture) => {
  for (const locale of ["C", "zh_CN.UTF-8"])
    assert.equal(fixture.digest({ LC_ALL: locale }), fixture.expected);
});

inventoryTest(
  "inventory hashes preserve file mode and symlink identity without following the link",
  (fixture) => {
    const relative = "packages/cli/dist/link.js";
    symlinkSync("missing-target", path.join(fixture.root, relative));
    const result = fixture.invoke("_paseo_build_stamp_hash_inventory", [fixture.root, relative]);
    assertExit(result);
    assert.equal(
      result.stdout.trim(),
      hash([relative, "symlink", "777", hash("missing-target"), ""].join("\0")),
    );
    const before = fixture.digest();
    chmodSync(path.join(fixture.root, "packages/cli/dist/index.js"), 0o755);
    assert.notEqual(fixture.digest(), before);
  },
);

inventoryTest(
  "inventory rejects contaminated hash output without emitting a usable digest",
  (fixture) => {
    const result = shell(
      'source "$1"; node() { command node "$@"; printf "unexpected stdout\\n"; }; _paseo_build_stamp_hash_inventory "$2" packages/cli/dist/index.js',
      [helper, fixture.root],
    );
    assertExit(result, 1);
    assert.equal(result.stdout, "");
    matches(result.stderr, /invalid inventory digest/i);
  },
);

for (const [target, legacy] of [
  ["target\n", "target"],
  ["target\n\n", "target"],
  ["\n", ""],
]) {
  inventoryTest(
    `symlink target ${JSON.stringify(target)} retains the v1 trailing-LF digest`,
    (fixture) => {
      const relative = "packages/cli/dist/link with\nnewline.js";
      symlinkSync(target, path.join(fixture.root, relative));
      const result = fixture.invoke("_paseo_build_stamp_hash_inventory", [fixture.root, relative]);
      assertExit(result);
      assert.equal(
        result.stdout.trim(),
        hash([relative, "symlink", "777", hash(legacy), ""].join("\0")),
      );
    },
  );
}

inventoryTest(
  "inventory path lists larger than ARG_MAX do not travel through argv",
  (fixture) => {
    const relative = `packages/cli/dist/${"x".repeat(230)}`,
      count = 12000;
    symlinkSync("target", path.join(fixture.root, relative));
    const result = shell(
      'ulimit -s 8192; source "$1"; files=(); for ((i=0; i<$4; i++)); do files+=("$3"); done; _paseo_build_stamp_hash_inventory "$2" "${files[@]}"',
      [helper, fixture.root, relative, String(count)],
      { timeout: 30000 },
    );
    assertExit(result);
    assert.equal(
      result.stdout.trim(),
      hash([relative, "symlink", "777", hash("target"), ""].join("\0").repeat(count)),
    );
  },
  30000,
);

test("manual request events cannot be redirected by the artifact stage-log output variable", (fixture) => {
  write(fixture.root, "request.log", "request start\n");
  write(fixture.root, "artifact.log", "artifact start\n");
  const result = fixture.invoke("paseo_build_stage", ["review:end"], {
    PASEO_BUILD_REQUEST_STAGE_LOG: path.join(fixture.root, "request.log"),
    PASEO_BUILD_STAGE_LOG: path.join(fixture.root, "artifact.log"),
  });
  assertExit(result);
  fileEquals(path.join(fixture.root, "request.log"), `request start\n${result.stdout}`);
  fileEquals(path.join(fixture.root, "artifact.log"), "artifact start\n");
});

test("Expo module preflight accepts tracked iOS-only and scoped modules", (fixture) => {
  const root = fixture.root;
  write(
    root,
    "packages/app/modules/@scope/ios-only/package.json",
    '{"name":"@scope/ios-only","version":"1.0.0"}',
  );
  write(root, "packages/app/modules/.stale/package.json", "not json");
  symlinkSync("@scope/ios-only", path.join(root, "packages/app/modules/ios-only-link"));
  git(root, "init", "-b", "main");
  git(root, "add", ".");
  const result = fixture.invoke("paseo_check_expo_modules", [root]);
  assertExit(result);
  matches(
    result.stdout,
    /OK packages\/app\/modules\/@scope\/ios-only/,
    /OK packages\/app\/modules\/ios-only-link/,
  );
  excludes(result.stderr, /\.stale/);
});

for (const [tracking, config, kind, status] of [
  ["tracked", '{"platforms":["ios"],"ios":{"modules":["PaseoWindowLayoutModule"]}}', "config", 0],
  ["untracked", '{"platforms":["ios"]}', "config", 1],
  ["ignored", '{"platforms":["ios"]}', "config", 1],
  ["tracked", "{invalid", "config", 1],
  ["tracked", "[]", "config", 1],
  ["tracked", "null", "config", 1],
  ["tracked", undefined, "config", 1],
  ["ignored", '{"name":"paseo-word-stream","version":"0.0.0"}', "package", 1],
]) {
  test(`Expo module ${tracking} ${kind}: ${config}`, (fixture) => {
    const root = fixture.root,
      relative = "packages/app/modules/paseo-window-layout";
    write(root, `${relative}/ios/PaseoWindowLayoutModule.swift`, "// native module\n");
    const metadata = `${relative}/${kind === "package" ? "package.json" : "expo-module.config.json"}`;
    if (config !== undefined) write(root, metadata, config);
    git(root, "init", "-b", "main");
    if (tracking === "tracked") git(root, "add", ".");
    if (tracking === "ignored") write(root, ".gitignore", `${relative}/\n`);
    const result = fixture.invoke("paseo_check_expo_modules", [root]);
    assertExit(result, status);
    if (status === 0)
      matches(
        result.stdout,
        /OK packages\/app\/modules\/paseo-window-layout/,
        /local module config=expo-module\.config\.json/,
      );
    else if (tracking !== "tracked") matches(result.stderr, /rejected untracked\/ignored module/);
    else if (config === undefined)
      matches(result.stderr, /package\.json is missing and no expo-module\.config\.json exists/);
    else matches(result.stderr, /expo-module\.config\.json cannot be parsed/);
    present(path.join(root, relative, "ios/PaseoWindowLayoutModule.swift"));
    if (config !== undefined) fileEquals(path.join(root, metadata), config);
  });
}

test("artifact run state distinguishes ready, failed, live, and abandoned attempts", (fixture) => {
  terminal(fixture.root);
  state(fixture, "ready", 0);
  rmSync(path.join(fixture.root, "result.env"));
  write(fixture.root, "exit-status", "7\n");
  state(fixture, "failed", 1);
  rmSync(path.join(fixture.root, "exit-status"));
  const child = spawn("bash", ["-c", "exec -a build-paseo-artifacts.sh sleep 5"], {
    stdio: "ignore",
  });
  try {
    const ticks = fixture.invoke("paseo_pid_start_ticks", [String(child.pid)]).stdout.trim();
    write(
      fixture.root,
      "pid.env",
      `paseo_artifact_pid=${child.pid}\npaseo_artifact_pid_start_ticks=${ticks}\npaseo_artifact_pid_command=build-paseo-artifacts.sh\n`,
    );
    state(fixture, "running", 3);
    child.kill("SIGTERM");
    state(fixture, "abandoned", 2);
  } finally {
    child.kill("SIGTERM");
  }
});

test("low-output wait helper reports a terminal state once", (fixture) => {
  terminal(fixture.root);
  const result = fixture.invoke("paseo_wait_for_artifact_run", [fixture.root, "1"]);
  assertExit(result);
  matches(result.stdout, /wait: ready/);
  assert.equal(result.stdout.trim().split("\n").length, 1);
});

for (const create of [true, false]) {
  test(`wait helper handles detached startup: ${create}`, (fixture) => {
    const runDir = path.join(fixture.root, "attempt");
    const creator = create
      ? spawn(
          "bash",
          [
            "-c",
            'sleep 1; mkdir -p "$1"; printf "paseo_artifact_build_status=ready\\npaseo_artifact_build_run_dir=%s\\n" "$1" >"$1/result.env"; printf "0\\n" >"$1/exit-status"',
            "creator",
            runDir,
          ],
          { stdio: "ignore" },
        )
      : null;
    try {
      const result = fixture.invoke("paseo_wait_for_artifact_run", [
        runDir,
        "1",
        create ? "3" : "1",
      ]);
      assertExit(result, create ? 0 : 2);
      for (const value of ["starting", create ? "ready" : "abandoned"])
        assert.equal(
          (result.stdout.match(new RegExp(`build-paseo wait: ${value}`, "g")) || []).length,
          1,
        );
    } finally {
      creator?.kill("SIGTERM");
    }
  });
}

test("heartbeat cleanup only records MCP deletion confirmation", (fixture) => {
  write(
    fixture.root,
    "heartbeat.env",
    "paseo_artifact_heartbeat_id=fixture-heartbeat\npaseo_artifact_heartbeat_status=created\npaseo_artifact_heartbeat_cleaned=0\n",
  );
  for (const confirmed of ["", "1"]) {
    const result = fixture.invoke("paseo_cleanup_artifact_heartbeat", [fixture.root], {
      PASEO_ARTIFACT_HEARTBEAT_DELETE_CONFIRMED: confirmed,
    });
    assertExit(result, confirmed ? 0 : 2);
    matches(read(fixture.root, "heartbeat.env"), confirmed ? /status=cleaned/ : /status=created/);
    if (confirmed) matches(read(fixture.root, "heartbeat.env"), /cleaned=1/);
    else matches(result.stderr, /first delete the heartbeat through the owning agent MCP tool/);
  }
});

test("heartbeat prompt contract does not require a PID before launch", () => {
  const skill = read(path.dirname(helper), "skills/build-paseo/SKILL.md");
  matches(skill, /docs\/local-build\.md/);
  matches(
    read(path.dirname(helper), "../docs/local-build.md"),
    /PID (?:会写入|will be written to) `?pid\.env/,
    /尚不知道真实后台 PID|尚不知道后台编排 PID|does not require a real PID/,
  );
});
