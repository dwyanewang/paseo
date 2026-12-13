import { spawnSync } from "node:child_process";
import { chmodSync, mkdirSync, renameSync, rmSync, writeFileSync } from "node:fs";
import path from "node:path";

export class ControlError extends Error {
  constructor(message, status = 1) {
    super(message);
    this.status = status;
  }
}

export function command(cwd, program, args, { input, allowFailure = false, env = {} } = {}) {
  const result = spawnSync(program, args, {
    cwd,
    input,
    encoding: "utf8",
    env: { ...process.env, ...env },
    maxBuffer: 64 * 1024 * 1024,
  });
  if (!allowFailure && (result.error || result.status !== 0)) {
    throw new ControlError(
      `${program}: ${result.error?.message || result.stderr}`,
      result.status || 1,
    );
  }
  return result;
}

export function repository(root) {
  function tip(ref) {
    return command(root, "git", ["rev-parse", "--verify", ref], {
      allowFailure: true,
    }).stdout.trim();
  }
  return { tip };
}

export function atomicWrite(file, content, mode = 0o600) {
  mkdirSync(path.dirname(file), { recursive: true });
  const temporary = `${file}.tmp.${process.pid}`;
  try {
    writeFileSync(temporary, content);
    chmodSync(temporary, mode);
    renameSync(temporary, file);
  } finally {
    rmSync(temporary, { force: true });
  }
}
