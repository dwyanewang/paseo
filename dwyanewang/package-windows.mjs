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
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const compiler = { name: "@esbuild/win32-x64", binaries: ["esbuild.exe"] };
const sherpa = {
  name: "sherpa-onnx-win-x64",
  binaries: [
    "sherpa-onnx.node",
    "sherpa-onnx-c-api.dll",
    "sherpa-onnx-cxx-api.dll",
    "onnxruntime.dll",
    "onnxruntime_providers_shared.dll",
  ],
};
const unpackedModules = "resources/app.asar.unpacked/node_modules";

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

function isWindowsX64(binary) {
  if (binary.length < 64 || binary.toString("ascii", 0, 2) !== "MZ") return false;
  const pe = binary.readUInt32LE(0x3c);
  return (
    pe + 6 <= binary.length &&
    binary.readUInt32LE(pe) === 0x4550 &&
    binary.readUInt16LE(pe + 4) === 0x8664
  );
}

function validatePackage(packageRoot, { name, binaries }, version) {
  const metadata = JSON.parse(readFileSync(path.join(packageRoot, "package.json")));
  if (
    metadata.name !== name ||
    metadata.version !== version ||
    !metadata.os.includes("win32") ||
    !metadata.cpu.includes("x64")
  ) {
    throw new Error(`Windows package must contain ${name}@${version} for win32-x64`);
  }
  for (const file of binaries) {
    if (!isWindowsX64(readFileSync(path.join(packageRoot, file)))) {
      throw new Error(`Windows package must contain a Windows x64 binary at ${name}/${file}`);
    }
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
  validatePackage(packageRoot, compiler, version);
  // The server's compiler-esbuild loader explicitly uses this physical path before
  // loading esbuild. It need not resolve a target-platform package inside app.asar.
  const destination = path.join(appOutDir, unpackedModules, compiler.name);
  rmSync(destination, { recursive: true, force: true });
  cpSync(packageRoot, destination, { recursive: true });
}

export function verifyWindowsArchive(archive, { compilerVersion, sherpaVersion, asar }) {
  const root = mkdtempSync(path.join(tmpdir(), "paseo-windows-verify-"));
  try {
    run(
      "unzip",
      [
        "-q",
        archive,
        "resources/app.asar",
        `${unpackedModules}/${compiler.name}/*`,
        `${unpackedModules}/${sherpa.name}/*`,
        "-d",
        root,
      ],
      undefined,
      true,
    );
    validatePackage(path.join(root, unpackedModules, compiler.name), compiler, compilerVersion);
    validatePackage(path.join(root, unpackedModules, sherpa.name), sherpa, sherpaVersion);

    const app = path.join(root, "resources/app.asar");
    const wrapper = JSON.parse(asar.extractFile(app, "node_modules/sherpa-onnx-node/package.json"));
    if (wrapper.version !== sherpaVersion) {
      throw new Error(`Windows ZIP must contain sherpa-onnx-node@${sherpaVersion}`);
    }
    for (const file of ["package.json", ...sherpa.binaries]) {
      const entry = `node_modules/${sherpa.name}/${file}`;
      if (!asar.statFile(app, entry).unpacked) {
        throw new Error(`app.asar must mark ${entry} as unpacked`);
      }
    }
    console.log(
      `Windows ZIP verified: ${compiler.name}@${compilerVersion}, ${sherpa.name}@${sherpaVersion}`,
    );
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
}

function stagePackage(stagingRoot, { name }, version) {
  const [packed] = JSON.parse(
    run(
      "npm",
      [
        "pack",
        `${name}@${version}`,
        "--ignore-scripts",
        "--json",
        "--pack-destination",
        stagingRoot,
      ],
      stagingRoot,
      true,
    ),
  );
  const packageRoot = path.join(stagingRoot, name);
  mkdirSync(packageRoot, { recursive: true });
  run("tar", ["-xzf", packed.filename, "--strip-components=1", "-C", packageRoot], stagingRoot);
  return packageRoot;
}

export function packageWindows(
  buildRoot,
  output = path.join(buildRoot, "packages/desktop/release"),
) {
  const serverRequire = createRequire(path.join(buildRoot, "packages/server/package.json"));
  const { version: compilerVersion } = serverRequire("esbuild/package.json");
  const { version: sherpaVersion } = serverRequire("sherpa-onnx-node/package.json");
  const desktopRoot = path.join(buildRoot, "packages/desktop");
  const desktopRequire = createRequire(path.join(desktopRoot, "package.json"));
  const asar = desktopRequire("@electron/asar");
  const workRoot = path.join(desktopRoot, ".dev");
  mkdirSync(workRoot, { recursive: true });
  const stagingRoot = mkdtempSync(path.join(workRoot, "windows-pack-"));
  try {
    const compilerRoot = stagePackage(stagingRoot, compiler, compilerVersion);
    const sherpaRoot = stagePackage(stagingRoot, sherpa, sherpaVersion);
    validatePackage(sherpaRoot, sherpa, sherpaVersion);
    const originalHook = path.join(desktopRoot, "scripts/after-pack.js");
    const helperUrl = pathToFileURL(fileURLToPath(import.meta.url)).href;
    const hook = path.join(stagingRoot, "after-pack.cjs");
    writeFileSync(
      hook,
      `exports.default = async context => {
      const { installWindowsCompiler } = await import(${JSON.stringify(helperUrl)});
      installWindowsCompiler(context, ${JSON.stringify(compilerRoot)}, ${JSON.stringify(compilerVersion)});
      const original = require(${JSON.stringify(originalHook)});
      await (original.default || original)(context);
    };\n`,
    );
    // Sherpa requires its sibling through app.asar. Include it before packing so
    // Electron indexes the files and loads the addon beside its DLLs on disk.
    const config = path.join(stagingRoot, "builder.json");
    writeFileSync(
      config,
      JSON.stringify({
        extends: path.join(desktopRoot, "electron-builder.yml"),
        directories: { output },
        afterPack: hook,
        files: [
          "!**/node_modules/sherpa-onnx-{linux,darwin,win}-*/**",
          { from: sherpaRoot, to: `node_modules/${sherpa.name}` },
        ],
        win: { asarUnpack: [`**/${sherpa.name}/**/*`] },
      }),
    );
    run(
      "npx",
      ["electron-builder", "--config", config, "--win", "zip", "--x64", "--publish", "never"],
      desktopRoot,
    );
    const productVersion = JSON.parse(readFileSync(path.join(buildRoot, "package.json"))).version;
    verifyWindowsArchive(path.join(output, `Paseo-Setup-${productVersion}-x64.zip`), {
      compilerVersion,
      sherpaVersion,
      asar,
    });
  } finally {
    rmSync(stagingRoot, { recursive: true, force: true });
  }
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  if (!process.argv[2] || !existsSync(process.argv[2]))
    throw new Error("Pass the product build root");
  packageWindows(path.resolve(process.argv[2]));
}
