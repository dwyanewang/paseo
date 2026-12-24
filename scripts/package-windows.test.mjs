import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { cpSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { test } from "node:test";
import * as asar from "@electron/asar";
import { installWindowsCompiler, verifyWindowsArchive } from "../dwyanewang/package-windows.mjs";
import { absent, write } from "./test-support/build-control.mjs";

const versions = { compilerVersion: "0.25.12", sherpaVersion: "1.12.28", asar };
const sherpaDir = "node_modules/sherpa-onnx-win-x64";

function windowsBinary(machine = 0x8664) {
  const header = Buffer.alloc(128);
  header.write("MZ");
  header.writeUInt32LE(64, 0x3c);
  header.write("PE", 64);
  header.writeUInt16LE(machine, 68);
  return header;
}

function windowsPackage(t) {
  const root = mkdtempSync(path.join(tmpdir(), "paseo-windows-"));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const packageRoot = path.join(root, "compiler");
  write(
    packageRoot,
    "package.json",
    JSON.stringify({
      name: "@esbuild/win32-x64",
      version: versions.compilerVersion,
      os: ["win32"],
      cpu: ["x64"],
    }),
  );
  write(packageRoot, "esbuild.exe", windowsBinary());
  const context = { appOutDir: path.join(root, "app"), electronPlatformName: "win32", arch: 1 };
  const resources = path.join(context.appOutDir, "resources");
  function zip() {
    const archive = path.join(root, "windows.zip");
    const result = spawnSync("zip", ["-qr", archive, "resources"], { cwd: context.appOutDir });
    assert.equal(result.status, 0);
    return archive;
  }
  return { root, packageRoot, context, resources, zip };
}

async function speechPackage(t, unpackDir = sherpaDir) {
  const { root, packageRoot, context, resources, zip } = windowsPackage(t);
  installWindowsCompiler(context, packageRoot, versions.compilerVersion);
  const src = path.join(root, "source");
  write(
    src,
    "node_modules/sherpa-onnx-node/package.json",
    JSON.stringify({
      name: "sherpa-onnx-node",
      version: versions.sherpaVersion,
      main: "sherpa-onnx.js",
    }),
  );
  write(src, "node_modules/sherpa-onnx-node/sherpa-onnx.js", "module.exports = {};");
  const native = path.join(src, sherpaDir);
  write(
    native,
    "package.json",
    JSON.stringify({
      name: "sherpa-onnx-win-x64",
      version: versions.sherpaVersion,
      os: ["win32"],
      cpu: ["x64"],
    }),
  );
  for (const file of [
    "sherpa-onnx.node",
    "sherpa-onnx-c-api.dll",
    "sherpa-onnx-cxx-api.dll",
    "onnxruntime.dll",
    "onnxruntime_providers_shared.dll",
  ]) {
    write(native, file, windowsBinary());
  }
  const app = path.join(resources, "app.asar");
  await asar.createPackageWithOptions(src, app, { unpackDir });
  return { zip, native, unpacked: path.join(`${app}.unpacked`, sherpaDir) };
}

test("ships the compiler at its physical path but rejects a ZIP missing Windows speech", (t) => {
  const { packageRoot, context, resources, zip } = windowsPackage(t);
  installWindowsCompiler(context, packageRoot, versions.compilerVersion);
  const binary = path.join(
    resources,
    "app.asar.unpacked/node_modules/@esbuild/win32-x64/esbuild.exe",
  );
  assert.deepEqual(readFileSync(binary), windowsBinary());
  assert.throws(() => verifyWindowsArchive(zip(), versions), /sherpa-onnx-win-x64/);
});

test("accepts matching Windows packages indexed and unpacked by Electron", async (t) => {
  const { zip } = await speechPackage(t);
  const archive = zip();
  verifyWindowsArchive(archive, versions);
  assert.throws(
    () => verifyWindowsArchive(archive, { ...versions, compilerVersion: "0.27.3" }),
    /must contain/,
  );
  assert.throws(
    () => verifyWindowsArchive(archive, { ...versions, sherpaVersion: "1.12.29" }),
    /must contain/,
  );
});

test("rejects a physical copy when Electron did not mark the addon as unpacked", async (t) => {
  const { zip, native, unpacked } = await speechPackage(t, "");
  cpSync(native, unpacked, { recursive: true });
  assert.throws(() => verifyWindowsArchive(zip(), versions), /app.asar must mark/);
});

test("rejects a missing ONNX runtime DLL", async (t) => {
  const { zip, unpacked } = await speechPackage(t);
  rmSync(path.join(unpacked, "onnxruntime.dll"));
  assert.throws(() => verifyWindowsArchive(zip(), versions), /onnxruntime\.dll/);
});

test("rejects a Windows ARM64 addon even with x64 package metadata", async (t) => {
  const { zip, unpacked } = await speechPackage(t);
  write(unpacked, "sherpa-onnx.node", windowsBinary(0xaa64));
  assert.throws(
    () => verifyWindowsArchive(zip(), versions),
    /Windows x64 binary.*sherpa-onnx\.node/,
  );
});

test("rejects a different target, version, or a Linux binary before copying it", (t) => {
  const { packageRoot, context } = windowsPackage(t);
  assert.throws(
    () => installWindowsCompiler({ ...context, arch: 3 }, packageRoot, versions.compilerVersion),
    /Windows x64/,
  );
  assert.throws(() => installWindowsCompiler(context, packageRoot, "0.27.3"), /must contain/);
  writeFileSync(path.join(packageRoot, "esbuild.exe"), "\x7fELF-linux-executable");
  assert.throws(
    () => installWindowsCompiler(context, packageRoot, versions.compilerVersion),
    /must contain/,
  );
  absent(context.appOutDir);
});

test("rejects a ZIP with only a host-platform binary", (t) => {
  const { root } = windowsPackage(t);
  writeFileSync(path.join(root, "esbuild"), "\x7fELF");
  const zip = path.join(root, "linux.zip");
  assert.equal(spawnSync("zip", ["-q", zip, "esbuild"], { cwd: root }).status, 0);
  assert.throws(() => verifyWindowsArchive(zip, versions), /unzip exited/);
});
