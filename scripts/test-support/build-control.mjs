import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import path from "node:path";

export function run(cwd, command, args, env = {}) {
  return spawnSync(command, args, {
    cwd,
    encoding: "utf8",
    env: { ...process.env, ...env },
    timeout: 30_000,
  });
}

export function shell(source, args = [], { label = "test", ...options } = {}) {
  return spawnSync("bash", ["-c", source, label, ...args], { encoding: "utf8", ...options });
}

export function assertExit(result, status = 0) {
  assert.equal(result.status, status, `${result.stdout}\n${result.stderr}`);
}

export function git(cwd, ...args) {
  const result = run(cwd, "git", args);
  assertExit(result);
  return result.stdout.trim();
}

export function read(root, relative) {
  return readFileSync(path.join(root, relative), "utf8");
}

export function write(root, relative, content, options) {
  mkdirSync(path.dirname(path.join(root, relative)), { recursive: true });
  writeFileSync(path.join(root, relative), content, options);
}

export function mkdir(root, relative) {
  mkdirSync(path.join(root, relative), { recursive: true });
}

export function commit(root, message, ...files) {
  git(root, "add", ...files);
  git(root, "commit", "-m", message);
}

export function cliArgs(options) {
  if (Array.isArray(options)) return options;
  const args = [];
  for (const [name, value] of Object.entries(options)) {
    const flag = `--${name.replace(/[A-Z]/g, (letter) => `-${letter.toLowerCase()}`)}`;
    args.push(flag);
    if (value !== true) args.push(...(Array.isArray(value) ? value : [value]));
  }
  return args;
}

export function text(file) {
  return readFileSync(file, "utf8");
}

export function matches(value, ...patterns) {
  for (const pattern of patterns) assert.match(value, pattern);
}

export function excludes(value, ...patterns) {
  for (const pattern of patterns) assert.doesNotMatch(value, pattern);
}

export function present(...files) {
  for (const file of files) assert.equal(existsSync(file), true, file);
}

export function absent(...files) {
  for (const file of files) assert.equal(existsSync(file), false, file);
}

export function fileEquals(file, expected) {
  assert.equal(text(file), expected);
}
