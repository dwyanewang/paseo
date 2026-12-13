import {
  matches,
  excludes,
  assertExit,
  mkdir,
  read,
  write,
} from "./test-support/build-control.mjs";
import { spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, rmSync, symlinkSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { test } from "vitest";

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const helper = path.join(repoRoot, "dwyanewang", "refresh-expo-router-types.mjs");

test("loads the SDK 57 typed-routes generator from router-server", () => {
  const fixtureRoot = mkdtempSync(path.join(tmpdir(), "paseo-expo-router-sdk57-"));
  try {
    const appRoot = path.join(fixtureRoot, "packages", "app");
    const generatorRoot = path.join(
      fixtureRoot,
      "node_modules/@expo/router-server/build/typed-routes",
    );
    mkdir(appRoot, "src/app");
    mkdirSync(generatorRoot, { recursive: true });
    write(appRoot, "package.json", '{"name":"router-sdk57-fixture"}\n');
    write(
      generatorRoot,
      "index.js",
      `
      const fs = require("node:fs");
      const path = require("node:path");
      exports.regenerateDeclarations = (directory) => {
        fs.writeFileSync(path.join(directory, "router.d.ts"), "declare module 'expo-router' {}\\n");
      };
    `,
    );
    const result = spawnSync(process.execPath, [helper, "--root", fixtureRoot], {
      encoding: "utf8",
      timeout: 10_000,
    });
    assertExit(result, 0);
    matches(result.stdout, /Expo Router types: refreshed/);
  } finally {
    rmSync(fixtureRoot, { force: true, recursive: true });
  }
});

test("regenerates Expo Router declarations from the selected product tree", () => {
  const fixtureRoot = mkdtempSync(path.join(tmpdir(), "paseo-expo-router-types-"));
  try {
    const appRoot = path.join(fixtureRoot, "packages", "app");
    const routeRoot = path.join(
      appRoot,
      "src",
      "app",
      "settings",
      "hosts",
      "[serverId]",
      "plugins",
      "[pluginId]",
    );
    const typesRoot = path.join(appRoot, ".expo", "types");
    mkdirSync(routeRoot, { recursive: true });
    mkdirSync(typesRoot, { recursive: true });
    write(appRoot, "package.json", '{"name":"router-fixture"}\n');
    write(appRoot, "src/app/index.tsx", "export default null;\n");
    write(routeRoot, "[screenId].tsx", "export default null;\n");
    write(typesRoot, "router.d.ts", "stale declaration\n");
    symlinkSync(path.join(repoRoot, "node_modules"), path.join(fixtureRoot, "node_modules"), "dir");

    const result = spawnSync(process.execPath, [helper, "--root", fixtureRoot], {
      encoding: "utf8",
      timeout: 10_000,
    });

    assertExit(result, 0);
    matches(result.stdout, /Expo Router types: refreshed/);
    const declaration = read(typesRoot, "router.d.ts");
    excludes(declaration, /stale declaration/);
    matches(declaration, /\/settings\/hosts\/\[serverId\]\/plugins\/\[pluginId\]\/\[screenId\]/);
  } finally {
    rmSync(fixtureRoot, { force: true, recursive: true });
  }
});
