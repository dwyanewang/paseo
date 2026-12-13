import { spawnSync } from "node:child_process";
import {
  cpSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const packageName = "@esbuild/win32-x64";
const binaryDirectory = "resources/app.asar.unpacked/node_modules/@esbuild/win32-x64";

function run(command, args, cwd, capture = false) {
  const result = spawnSync(command, args, {
    cwd,
    stdio: capture ? "pipe" : "inherit",
    maxBuffer: 32 * 1024 * 1024,
  });
  if (result.error) throw result.error;
  if (result.status !== 0)
    throw new Error(`${command} exited with ${result.status}: ${result.stderr || ""}`);
  return result.stdout;
}

function validatePackage(metadata, version, binary) {
  if (
    metadata.name !== packageName ||
    metadata.version !== version ||
    !metadata.os.includes("win32") ||
    !metadata.cpu.includes("x64") ||
    binary.subarray(0, 2).toString() !== "MZ"
  ) {
    throw new Error(
      `Windows package must contain ${packageName}@${version} and a Windows executable`,
    );
  }
}

export function installWindowsCompiler(
  { appOutDir, electronPlatformName, arch },
  packageRoot,
  version,
) {
  if (electronPlatformName !== "win32" || arch !== 1) {
    throw new Error("The local Windows packager requires a Windows x64 target");
  }
  validatePackage(
    JSON.parse(readFileSync(path.join(packageRoot, "package.json"))),
    version,
    readFileSync(path.join(packageRoot, "esbuild.exe")),
  );
  // The server's compiler-esbuild loader explicitly uses this physical path before
  // loading esbuild. It need not resolve a target-platform package inside app.asar.
  const destination = path.join(appOutDir, binaryDirectory);
  rmSync(destination, { recursive: true, force: true });
  cpSync(packageRoot, destination, { recursive: true });
}

export function verifyWindowsArchive(archive, version) {
  const metadata = run(
    "unzip",
    ["-p", archive, `${binaryDirectory}/package.json`],
    undefined,
    true,
  );
  const binary = run("unzip", ["-p", archive, `${binaryDirectory}/esbuild.exe`], undefined, true);
  validatePackage(JSON.parse(metadata), version, binary);
  console.log(`Windows ZIP verified: ${packageName}@${version}`);
}

export function packageWindows(buildRoot) {
  const serverRequire = createRequire(path.join(buildRoot, "packages/server/package.json"));
  const { version } = serverRequire("esbuild/package.json");
  const workRoot = path.join(buildRoot, ".dev");
  mkdirSync(workRoot, { recursive: true });
  const stagingRoot = mkdtempSync(path.join(workRoot, "windows-compiler-"));
  try {
    const packed = JSON.parse(
      run(
        "npm",
        ["pack", `${packageName}@${version}`, "--ignore-scripts", "--json"],
        stagingRoot,
        true,
      ),
    );
    const packageRoot = path.join(stagingRoot, "package");
    run("tar", ["-xzf", packed[0].filename], stagingRoot);
    const desktopRoot = path.join(buildRoot, "packages/desktop");
    const originalHook = path.join(desktopRoot, "scripts/after-pack.js");
    const helperUrl = pathToFileURL(fileURLToPath(import.meta.url)).href;
    const hook = path.join(stagingRoot, "after-pack.cjs");
    writeFileSync(
      hook,
      `exports.default = async context => {
      const { installWindowsCompiler } = await import(${JSON.stringify(helperUrl)});
      installWindowsCompiler(context, ${JSON.stringify(packageRoot)}, ${JSON.stringify(version)});
      const original = require(${JSON.stringify(originalHook)});
      await (original.default || original)(context);
    };\n`,
    );
    const config = path.join(stagingRoot, "builder.json");
    writeFileSync(
      config,
      JSON.stringify({ extends: path.join(desktopRoot, "electron-builder.yml"), afterPack: hook }),
    );
    run(
      "npx",
      ["electron-builder", "--config", config, "--win", "zip", "--x64", "--publish", "never"],
      desktopRoot,
    );
    const productVersion = JSON.parse(readFileSync(path.join(buildRoot, "package.json"))).version;
    verifyWindowsArchive(
      path.join(desktopRoot, "release", `Paseo-Setup-${productVersion}-x64.zip`),
      version,
    );
  } finally {
    rmSync(stagingRoot, { recursive: true, force: true });
  }
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  if (!process.argv[2] || !existsSync(process.argv[2]))
    throw new Error("Pass the product build root");
  packageWindows(path.resolve(process.argv[2]));
}
