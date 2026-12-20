import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, readdirSync, rmSync, symlinkSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  cliArgs,
  assertExit,
  matches,
  text,
  absent,
  fileEquals,
  commit,
  git,
  write,
} from "./test-support/build-control.mjs";

const helper = fileURLToPath(
  new URL("../dwyanewang/prepare-patched-dependencies.mjs", import.meta.url),
);
const fixtures = [];
const patchName = "example+1.0.0.patch";
function registration(name = "example", cwd = ".") {
  return {
    nodeModulesPath: path.posix.join(cwd, "node_modules", name),
    patchPrefix: `${name}+`,
    cwd,
  };
}
function patch(name = "example", before = "old", after = "new") {
  return `diff --git a/node_modules/${name}/value.txt b/node_modules/${name}/value.txt
--- a/node_modules/${name}/value.txt
+++ b/node_modules/${name}/value.txt
@@ -1 +1 @@
-${before}
+${after}
`;
}
function registry(root, entries) {
  write(
    root,
    "scripts/postinstall-patches.mjs",
    `const patchedPackages = ${typeof entries === "string" ? entries : JSON.stringify(entries)};\n`,
  );
}
function fixture(entries = [registration()], patches = { [patchName]: patch() }) {
  const root = mkdtempSync(path.join(tmpdir(), "paseo-patch-"));
  fixtures.push(root);
  registry(root, entries);
  write(root, "patches/.keep", "");
  for (const [name, content] of Object.entries(patches)) write(root, `patches/${name}`, content);
  return root;
}
function run(root, action, options = {}) {
  return spawnSync(
    "node",
    [
      helper,
      action,
      ...(action === "check-install-log" ? [] : ["--root", root]),
      ...cliArgs(Object.fromEntries(Object.entries(options).filter(([key]) => key !== "root"))),
    ],
    { cwd: root, encoding: "utf8" },
  );
}
function reject(root, action, message, options) {
  const result = run(root, action, options);
  assert.notEqual(result.status, 0);
  matches(result.stderr, message);
}
function transition(oldEntries, newEntries, before, after) {
  const root = fixture(oldEntries, before);
  git(root, "init", "-b", "main");
  git(root, "config", "user.name", "Test User");
  git(root, "config", "user.email", "test@example.com");
  commit(root, "before", ".");
  const oldRef = git(root, "rev-parse", "HEAD");
  for (const name of readdirSync(path.join(root, "patches"))) {
    if (name.endsWith(".patch")) rmSync(path.join(root, "patches", name));
  }
  for (const [name, content] of Object.entries(after)) write(root, `patches/${name}`, content);
  registry(root, newEntries);
  commit(root, "after", ".");
  return { root, oldRef, newRef: "HEAD", stateFile: path.join(root, "state.json") };
}

try {
  for (const [entries, message] of [
    [[registration(), registration()], /duplicate patch registration/],
    [
      [registration(), { ...registration("example-copy"), patchPrefix: "example+" }],
      /would apply .* more than once from cwd/,
    ],
  ])
    reject(fixture(entries), "validate", message);

  const newFilePatch = `diff --git a/b/node_modules/example/created.txt b/node_modules/example/created.txt
new file mode 100644
--- /dev/null
+++ b/node_modules/example/created.txt
@@ -0,0 +1 @@
+created
`;
  const created = fixture([registration()], { [patchName]: newFilePatch });
  assertExit(run(created, "validate"));
  git(created, "init", "-b", "main");
  git(created, "apply", `patches/${patchName}`);
  fileEquals(path.join(created, "node_modules/example/created.txt"), "created\n");
  assertExit(run(created, "verify"));
  reject(
    fixture([registration()], {
      [patchName]: newFilePatch.replace(
        "+++ b/node_modules/example/created.txt",
        "+++ b/node_modules/outside/created.txt",
      ),
    }),
    "validate",
    /new-file target disagrees with diff --git/,
  );
  reject(
    fixture([registration()], {
      [patchName]: newFilePatch.replaceAll(
        "node_modules/example/created.txt",
        "node_modules/outside/created.txt",
      ),
    }),
    "validate",
    /target is outside/,
  );

  const zero = fixture([registration()], {
    [patchName]: `diff --git a/node_modules/example/value.txt b/node_modules/example/value.txt
--- a/node_modules/example/value.txt
+++ b/node_modules/example/value.txt
@@ -1,2 +1,2 @@
-old1
-old2
+new1
+new2
@@ -4 +4 @@
-old4
+new4
`,
  });
  write(zero, "node_modules/example/value.txt", "new1\nnew2\nmiddle\nnew4\n");
  assertExit(run(zero, "verify"));
  rmSync(path.join(zero, "node_modules/example/value.txt"));
  reject(zero, "verify", /git apply reverse-check failed:.*patch reverse dry-run failed:/s);

  const example = registration(),
    stable = registration("stable"),
    app = registration("example", "packages/app");
  const initial = { [patchName]: patch("example", "old", "first") };
  const current = { [patchName]: patch() };
  const models = [
    { label: "deduplicate", old: [example, example], before: current, count: 3, changed: [] },
    { label: "refresh" },
    {
      label: "replay all",
      old: [example, stable],
      next: [example, stable],
      before: { ...initial, "stable+1.0.0.patch": patch("stable") },
      after: { ...current, "stable+1.0.0.patch": patch("stable") },
    },
    { label: "move to app", next: [app], before: current, count: 2, changed: [] },
    { label: "remove dependency", next: [], before: current, after: {} },
    { label: "delete patch", before: current, after: {} },
    {
      label: "rename patch",
      before: current,
      after: { "example+2.0.0.patch": patch() },
      changed: [patchName, "example+2.0.0.patch"],
    },
  ];
  let refresh;
  for (const variant of models) {
    const model = {
      old: [example],
      next: [example],
      before: initial,
      after: current,
      changed: [patchName],
      ...variant,
    };
    const request = transition(model.old, model.next, model.before, model.after);
    const { root, stateFile } = request;
    const required = [...new Set(model.next.map((entry) => entry.nodeModulesPath))].sort();
    const removed = [
      ...new Set([...model.old, ...model.next].map((entry) => entry.nodeModulesPath)),
    ].sort();
    for (const packagePath of removed) write(root, `${packagePath}/value.txt`, "first\n");
    write(root, "node_modules/unrelated/keep.txt", "keep\n");
    assertExit(run(root, "prepare", request));
    const result = JSON.parse(text(stateFile));
    assert.deepEqual(result.refreshedPackagePaths, removed, model.label);
    assert.deepEqual(result.requiredPackagePaths, required, model.label);
    if (model.changed)
      assert.deepEqual(
        result.changedPatchFiles,
        model.changed.map((name) => `patches/${name}`),
        model.label,
      );
    if (model.count)
      assert.equal(result.changedRegistryRegistrationCount, model.count, model.label);
    absent(...removed.map((relative) => path.join(root, relative)));
    fileEquals(path.join(root, "node_modules/unrelated/keep.txt"), "keep\n");
    if (model.label === "refresh") {
      refresh = request;
      continue;
    }
    if (model.label === "replay all") {
      for (const name of ["example", "stable"]) {
        write(root, `node_modules/${name}/value.txt`, "old\n");
        git(root, "apply", `patches/${name}+1.0.0.patch`);
      }
      assertExit(run(root, "verify", { stateFile }));
    }
    if (model.label === "remove dependency") assertExit(run(root, "verify", { stateFile }));
  }
  write(refresh.root, "node_modules/example/value.txt", "new\n");
  assertExit(run(refresh.root, "verify", { stateFile: refresh.stateFile }));
  rmSync(path.join(refresh.root, "node_modules/example"), { recursive: true });
  reject(refresh.root, "verify", /installed package .* is missing: node_modules\/example/);
  write(refresh.root, "node_modules/example/value.txt", "old\n");
  reject(refresh.root, "verify", /is not applied to the installed dependency tree/, {
    stateFile: refresh.stateFile,
  });

  for (const installed of [[example], [app], [example, app]]) {
    const request = transition([example, app], [example, app], initial, current);
    assertExit(run(request.root, "prepare", request));
    reject(request.root, "verify", /installed package .* is missing/);
    reject(request.root, "verify", /did not restore refreshed package/, {
      stateFile: request.stateFile,
    });
    for (const entry of installed)
      write(request.root, `${entry.nodeModulesPath}/value.txt`, "new\n");
    assertExit(run(request.root, "verify"));
    assertExit(run(request.root, "verify", { stateFile: request.stateFile }));
    // A valid hoisted copy cannot hide an unpatched workspace-local copy.
    if (installed.length === 2) {
      write(request.root, `${app.nodeModulesPath}/value.txt`, "old\n");
      reject(request.root, "verify", /is not applied to the installed dependency tree/, {
        stateFile: request.stateFile,
      });
    }
  }

  const escaped = transition([example], [example], initial, current);
  const outside = fixture([], {});
  write(outside, "example/keep.txt", "keep\n");
  symlinkSync(outside, path.join(escaped.root, "node_modules"), "dir");
  reject(
    escaped.root,
    "prepare",
    /refusing to remove symlinked path outside product root/,
    escaped,
  );
  fileEquals(path.join(outside, "example/keep.txt"), "keep\n");
  const unmapped = transition(
    [],
    [],
    { "orphan+1.0.0.patch": patch() },
    { "orphan+1.0.0.patch": patch("example", "old", "later") },
  );
  reject(
    unmapped.root,
    "prepare",
    /has no registration in scripts\/postinstall-patches\.mjs/,
    unmapped,
  );

  const log = path.join(refresh.root, "npm-install.log");
  write(
    refresh.root,
    "npm-install.log",
    "\u001b[31m**ERROR**\u001b[39m Failed to apply patch for package example\n",
  );
  reject(refresh.root, "check-install-log", /npm install reported a patch application failure/, {
    log,
  });
  write(refresh.root, "npm-install.log", "added 1 package in 1s\n");
  assertExit(run(refresh.root, "check-install-log", { log }));

  const lock = { name: "fixture", packages: { "node_modules/b": {}, "node_modules/a": {} } };
  const original = `${JSON.stringify(lock, null, 2)}\n`;
  const lockRoot = fixture([], {}),
    lockFile = path.join(lockRoot, "package-lock.json");
  write(lockRoot, "package-lock.json", original);
  git(lockRoot, "init", "-b", "main");
  git(lockRoot, "config", "user.name", "Test User");
  git(lockRoot, "config", "user.email", "test@example.com");
  commit(lockRoot, "lock", ".");
  const reordered = { name: "fixture", packages: { "node_modules/a": {}, "node_modules/b": {} } };
  for (const [value, stray, restore] of [
    [reordered, false, true],
    [{ ...reordered, lockfileVersion: 3 }, false, false],
    [reordered, true, false],
  ]) {
    const contents = `${JSON.stringify(value, null, 2)}\n`;
    write(lockRoot, "package-lock.json", contents);
    if (stray) write(lockRoot, "stray.txt", "untracked\n");
    assertExit(run(lockRoot, "restore-reordered-lockfile"));
    fileEquals(lockFile, restore ? original : contents);
    if (restore) assert.equal(git(lockRoot, "status", "--porcelain"), "");
  }
  console.log("prepare-patched-dependencies: all checks passed");
} finally {
  for (const root of fixtures) rmSync(root, { recursive: true, force: true });
}
