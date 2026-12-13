import { fileEquals, absent } from "./test-support/build-control.mjs";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { test } from "node:test";
import { installWindowsCompiler, verifyWindowsArchive } from "../dwyanewang/package-windows.mjs";

function withPackage(callback) {
  const root = mkdtempSync(path.join(tmpdir(), "paseo-windows-compiler-"));
  const packageRoot = path.join(root, "package");
  mkdirSync(packageRoot);
  writeFileSync(
    path.join(packageRoot, "package.json"),
    JSON.stringify({
      name: "@esbuild/win32-x64",
      version: "0.25.12",
      os: ["win32"],
      cpu: ["x64"],
    }),
  );
  writeFileSync(path.join(packageRoot, "esbuild.exe"), "MZ-windows-executable");
  const context = { appOutDir: path.join(root, "app"), electronPlatformName: "win32", arch: 1 };
  try {
    callback({ root, packageRoot, context });
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
}

test("ships the matching Windows compiler at the physical path used by the server loader", () => {
  withPackage(({ root, packageRoot, context }) => {
    installWindowsCompiler(context, packageRoot, "0.25.12");
    const binary = path.join(
      context.appOutDir,
      "resources/app.asar.unpacked/node_modules/@esbuild/win32-x64/esbuild.exe",
    );
    fileEquals(binary, "MZ-windows-executable");
    const zip = path.join(root, "windows.zip");
    const result = spawnSync("zip", ["-qr", zip, "resources"], { cwd: context.appOutDir });
    assert.equal(result.status, 0);
    verifyWindowsArchive(zip, "0.25.12");
    assert.throws(() => verifyWindowsArchive(zip, "0.27.3"), /must contain/);
  });
});

test("rejects a different target, version, or a Linux binary before copying it", () => {
  withPackage(({ packageRoot, context }) => {
    assert.throws(
      () => installWindowsCompiler({ ...context, arch: 3 }, packageRoot, "0.25.12"),
      /Windows x64/,
    );
    assert.throws(() => installWindowsCompiler(context, packageRoot, "0.27.3"), /must contain/);
    writeFileSync(path.join(packageRoot, "esbuild.exe"), "\x7fELF-linux-executable");
    assert.throws(() => installWindowsCompiler(context, packageRoot, "0.25.12"), /must contain/);
    absent(context.appOutDir);
  });
});

test("rejects a ZIP with only a host-platform binary", () => {
  withPackage(({ root }) => {
    writeFileSync(path.join(root, "esbuild"), "\x7fELF");
    const zip = path.join(root, "linux.zip");
    assert.equal(spawnSync("zip", ["-q", zip, "esbuild"], { cwd: root }).status, 0);
    assert.throws(() => verifyWindowsArchive(zip, "0.25.12"), /unzip exited/);
  });
});
