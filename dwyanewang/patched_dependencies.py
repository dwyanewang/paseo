"""Validate the literal patch registry and refresh only its installed packages."""
import collections
import json
import posixpath
import re
import shutil
import subprocess
import sys
from pathlib import Path

from lifecycle import ControlError, atomic_write, command, main, need


def json_value(source):
    def invalid_constant(value):
        raise ValueError(f"invalid JSON constant: {value}")
    return json.loads(source, parse_constant=invalid_constant)


def parse_registry(source):
    declarations = list(re.finditer(r"\b(?:const|let|var)\s+patchedPackages\s*=\s*", source))
    need(len(declarations) == 1, f"expected exactly one patchedPackages declaration, found {len(declarations)}")
    offset = declarations[0].end()
    pattern = re.compile(r'\s+|//[^\n]*|/\*[\s\S]*?\*/|"(?:\\[\s\S]|[^"\\\r\n])*"|[A-Za-z_$][A-Za-z0-9_$]*|[{}\[\],:]')

    def next_token():
        nonlocal offset
        while offset < len(source):
            token = pattern.match(source, offset)
            need(token, f"expected a literal registry token at byte {offset}")
            offset = token.end()
            value = token.group()
            if not value.isspace() and not value.startswith(("//", "/*")):
                return value
        raise ControlError("unexpected end of registry")

    def expect(value):
        need(next_token() == value, f"expected {json.dumps(value)}")

    def string(value):
        need(value.startswith('"'), "expected a JSON-style double-quoted string literal")
        return json_value(value)

    expect("[")
    entries, token = [], next_token()
    while token != "]":
        need(token == "{", 'expected "{"')
        entry, token = {}, next_token()
        while token != "}":
            key = string(token) if token.startswith('"') else token
            need(token.startswith('"') or re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", token), "expected an object key")
            need(key not in entry, f"duplicate object key {key}")
            expect(":")
            entry[key] = string(next_token())
            token = next_token()
            if token == ",":
                token = next_token()
            else:
                need(token == "}", 'expected ","')
        entries.append(entry)
        token = next_token()
        if token == ",":
            token = next_token()
        else:
            need(token == "]", 'expected ","')
    return entries


def relative(value, label, allow_dot=False):
    need(isinstance(value, str) and value and "\\" not in value, f"{label} must be a non-empty POSIX relative path")
    normalized = posixpath.normpath(value)
    need(not value.startswith("/") and normalized != ".." and not normalized.startswith("../"), f"{label} escapes the product root: {value}")
    need(allow_dot or normalized != ".", f"{label} may not be .")
    return normalized


def package_segments(value):
    segments = value.split("/")
    return all(segments) and (len(segments) == 1 or (len(segments) == 2 and segments[0].startswith("@")))


def registry(source, allow_duplicates=False):
    entries, seen = [], set()
    for index, entry in enumerate(parse_registry(source), 1):
        extra = set(entry) - {"cwd", "nodeModulesPath", "patchPrefix"}
        need(not extra, f"registration {index} has unsupported keys: {', '.join(sorted(extra))}")
        cwd = relative(entry.get("cwd", "."), f"registration {index} cwd", True)
        target = relative(entry.get("nodeModulesPath"), f"registration {index} nodeModulesPath")
        prefix = entry.get("patchPrefix")
        need(isinstance(prefix, str) and prefix and "/" not in prefix and "\\" not in prefix, f"registration {index} patchPrefix must be a non-empty filename prefix")
        package = posixpath.relpath(target, cwd)
        need(package.startswith("node_modules/"), f"registration {index} nodeModulesPath must be inside {cwd}/node_modules")
        need(package_segments(package[len("node_modules/"):]), f"registration {index} nodeModulesPath must name one package root")
        key = cwd, target, prefix
        need(allow_duplicates or key not in seen, f"duplicate patch registration: cwd={cwd}, nodeModulesPath={target}, patchPrefix={prefix}")
        seen.add(key)
        entries.append(dict(cwd=cwd, nodeModulesPath=target, patchPrefix=prefix))
    return entries


def matching(entries, patch):
    return [entry for entry in entries if patch.startswith(entry["patchPrefix"])]


def key(entry):
    return entry["cwd"], entry["nodeModulesPath"], entry["patchPrefix"]


def inventory(root):
    source = root / "scripts/postinstall-patches.mjs"
    need(source.is_file(), "missing scripts/postinstall-patches.mjs")
    entries, assignments, scheduled = registry(source.read_text()), [], set()
    directory = root / "patches"
    patches = sorted(file for file in directory.iterdir() if file.is_file() and file.suffix == ".patch") if directory.exists() else []
    for patch in patches:
        matches = matching(entries, patch.name)
        need(matches, f"patches/{patch.name} has no registration in scripts/postinstall-patches.mjs")
        source = patch.read_text()
        headers = list(re.finditer(r"^diff --git a/(\S+) b/(\S+)$", source, re.M))
        need(headers, f"patches/{patch.name} has no diff --git targets")
        targets = []
        for index, header in enumerate(headers):
            before, after = header.groups()
            block = source[header.end():headers[index + 1].start() if index + 1 < len(headers) else len(source)]
            old = re.search(r"^--- (\S+)$", block, re.M)
            new = re.search(r"^\+\+\+ (\S+)$", block, re.M)
            # A /dev/null side has no filesystem target; Git uses the existing side.
            if old and old[1] == "/dev/null":
                need(new and new[1] == "b/" + after, f"patches/{patch.name} new-file target disagrees with diff --git")
                before = after
            elif new and new[1] == "/dev/null":
                need(old and old[1] == "a/" + before, f"patches/{patch.name} deleted-file target disagrees with diff --git")
                after = before
            targets.append((before, after))
        for entry in matches:
            schedule = entry["cwd"], patch.name
            need(schedule not in scheduled, f"would apply patches/{patch.name} more than once from cwd {entry['cwd']}")
            scheduled.add(schedule)
            package = posixpath.relpath(entry["nodeModulesPath"], entry["cwd"])
            for before, after in targets:
                need(all(target == package or target.startswith(package + "/") for target in (before, after)), f"patches/{patch.name} target is outside {entry['nodeModulesPath']}: {before} -> {after}")
            assignments.append(dict(patchFile=patch.name, **entry))
    return entries, assignments


def registry_at(root, commit):
    source = f"{commit}:scripts/postinstall-patches.mjs"
    if command(root, "git", ["cat-file", "-e", source], allow_failure=True).returncode:
        return []
    return registry(command(root, "git", ["show", source]).stdout, True)


def resolve_commit(root, ref):
    result = command(root, "git", ["rev-parse", "--verify", "--end-of-options", ref + "^{commit}"], allow_failure=True)
    need(result.returncode == 0, f"not a commit: {ref}")
    return result.stdout.strip()


def installed_path(root, value):
    normalized = relative(value, "installed package path")
    need(normalized == value, f"refusing to remove non-normalized path: {value}")
    segments = value.split("/")
    need(segments.count("node_modules") == 1 and package_segments("/".join(segments[segments.index("node_modules") + 1:])), f"refusing to remove non-package path: {value}")
    absolute = root / value
    if absolute.exists():
        need(absolute.resolve().is_relative_to(root) and absolute.resolve() != root, f"refusing to remove symlinked path outside product root: {value}")
    return absolute


def prepare(root, old_ref, new_ref, state_file):
    entries, _ = inventory(root)
    old, new = resolve_commit(root, old_ref), resolve_commit(root, new_ref)
    old_entries, new_entries = registry_at(root, old), registry_at(root, new)
    need(collections.Counter(map(key, entries)) == collections.Counter(map(key, new_entries)), "working tree patch registry does not match --new-ref")
    old_counts, new_counts = collections.Counter(map(key, old_entries)), collections.Counter(map(key, new_entries))
    changed_keys = {value for value in old_counts.keys() | new_counts.keys() if old_counts[value] != new_counts[value]}
    changed_old, changed_new = ([entry for entry in group if key(entry) in changed_keys] for group in (old_entries, new_entries))
    new_paths = {entry["nodeModulesPath"] for entry in new_entries}
    changed = command(root, "git", ["diff", "--name-only", "-z", "--no-renames", old, new, "--", "patches"]).stdout.split("\0")[:-1]
    for file in changed:
        need(re.fullmatch(r"patches/[^/]+\.patch", file), f"unsupported changed path under patches/: {file}")
        relative(file, "changed patch path")
    removals = new_paths | {entry["nodeModulesPath"] for entry in changed_old if entry["nodeModulesPath"] not in new_paths}
    for file in changed:
        matches = {key(entry): entry for entry in matching(old_entries, posixpath.basename(file)) + matching(new_entries, posixpath.basename(file))}
        need(matches, f"{file} has no registration in either old or candidate scripts/postinstall-patches.mjs")
        scheduled = set()
        for entry in matches.values():
            need(entry["cwd"] not in scheduled, f"cannot map {file} uniquely for cwd {entry['cwd']}")
            scheduled.add(entry["cwd"])
            removals.add(entry["nodeModulesPath"])
    for value in sorted(removals):
        absolute = installed_path(root, value)
        if not absolute.exists():
            print(f"Patch refresh: {value} is not currently installed; no removal needed.")
            continue
        if absolute.is_symlink() or absolute.is_file():
            absolute.unlink()
        else:
            shutil.rmtree(absolute)
        print(f"Patch refresh: removed {value}.")
    atomic_write(state_file, json.dumps(dict(changedPatchFiles=changed, changedRegistryRegistrationCount=len(changed_old) + len(changed_new), refreshedPackagePaths=sorted(removals), requiredPackagePaths=sorted(new_paths)), indent=2) + "\n")


def verify(root, state_file):
    entries, assignments = inventory(root)

    def alternative_installed(entry, allowed_paths=None):
        # The registry can cover both hoisted and workspace-local copies of one package.
        # npm may install either location, but every installed copy still needs verification.
        package = posixpath.relpath(entry["nodeModulesPath"], entry["cwd"])
        return any(
            other["patchPrefix"] == entry["patchPrefix"]
            and posixpath.relpath(other["nodeModulesPath"], other["cwd"]) == package
            and (allowed_paths is None or other["nodeModulesPath"] in allowed_paths)
            and installed_path(root, other["nodeModulesPath"]).exists()
            for other in entries
        )

    if state_file:
        state = json_value(Path(state_file).read_text())
        need(isinstance(state.get("requiredPackagePaths"), list), "refresh state is missing requiredPackagePaths")
        for package in set(state["requiredPackagePaths"]):
            entry = next((entry for entry in entries if entry["nodeModulesPath"] == package), None)
            need(installed_path(root, package).exists() or (entry and alternative_installed(entry, state["requiredPackagePaths"])), f"npm install did not restore refreshed package {package}")
    verified = 0
    for entry in assignments:
        if not installed_path(root, entry["nodeModulesPath"]).exists():
            need(alternative_installed(entry), f"installed package for patches/{entry['patchFile']} is missing: {entry['nodeModulesPath']}")
            continue
        patch, cwd = root / "patches" / entry["patchFile"], root / entry["cwd"]
        # From a subdirectory, git apply silently skips paths outside that prefix.
        # Run at the root and prepend the workspace to check its actual installed copy.
        directory = ["--directory=" + entry["cwd"]] if entry["cwd"] != "." else []
        git_result = command(root, "git", ["apply", "--reverse", "--check", *directory, patch], allow_failure=True)
        if git_result.returncode:
            result = command(cwd, "patch", ["--dry-run", "--reverse", "--batch", "-p1", "--input", patch], allow_failure=True)
            output = result.stdout + "\n" + result.stderr
            rejected = re.search(r"unreversed patch detected|ignoring -r|skipping patch|hunk .* failed|can't find file to patch|malformed patch", output, re.I)
            need(result.returncode == 0 and not rejected, f"patches/{entry['patchFile']} is not applied to the installed dependency tree; git apply reverse-check failed: {git_result.stdout}{git_result.stderr}; patch reverse dry-run failed: {output}")
        verified += 1
    print(f"Patch verification passed for {verified} installed patch application(s).")


def check_install_log(file):
    log = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", Path(file).read_text())
    patterns = [r"postinstall-patches:\s*patch-package failed", r"\*\*ERROR\*\*\s*Failed to apply patch for package", r"patch-package[^\n]*failed to apply patch", r"Failed to apply patch file"]
    need(not any(re.search(pattern, log, re.I) for pattern in patterns), "npm install reported a patch application failure despite its final status")


def restore_lockfile(root):
    if command(root, "git", ["status", "--porcelain=v1", "-z"]).stdout != " M package-lock.json\0":
        return
    committed = subprocess.run(["git", "show", "HEAD:package-lock.json"], cwd=root, capture_output=True, text=True)
    need(committed.returncode == 0, f"git show failed: {committed.stderr}")
    file = root / "package-lock.json"
    def canonical(value):
        if isinstance(value, list):
            return [canonical(item) for item in value]
        if isinstance(value, dict):
            return {key: canonical(item) for key, item in value.items()}
        if isinstance(value, float) and value.is_integer():
            return int(value)
        return value

    def identity(source):
        return json.dumps(canonical(json_value(source)), sort_keys=True, separators=(",", ":"))

    if identity(committed.stdout) == identity(file.read_text()):
        file.write_text(committed.stdout)
        print("Restored package-lock.json: npm install changed only its key order.")


def run():
    argv = sys.argv[1:]
    actions = {
        "validate": (["--root"], [], "validate requires only --root PATH"),
        "prepare": (["--root", "--old-ref", "--new-ref", "--state-file"], [], "prepare received unknown arguments"),
        "verify": (["--root"], ["--state-file"], "verify received unknown arguments"),
        "restore-reordered-lockfile": (["--root"], [], "restore-reordered-lockfile requires only --root PATH"),
        "check-install-log": (["--log"], [], "check-install-log requires only --log PATH"),
    }
    if not argv or argv[0] in ("-h", "--help"):
        print("Usage: node prepare-patched-dependencies.mjs validate|prepare|verify|restore-reordered-lockfile --root PATH | check-install-log --log PATH")
        return 0 if argv else 2
    action, flags = argv[0], argv[1:]
    need(len(flags) % 2 == 0, f"invalid arguments for {action}")
    values = {}
    for flag, value in zip(flags[::2], flags[1::2]):
        need(flag.startswith("--"), f"invalid arguments for {action}")
        need(flag not in values, f"{flag} may only be specified once")
        values[flag] = value
    if action != "check-install-log":
        need(values.get("--root"), f"{action} requires --root PATH")
    need(action in actions, f"unknown command: {action}")
    required, optional, message = actions[action]
    for flag in required:
        need(values.get(flag), f"prepare requires {flag}" if action == "prepare" else message)
    need(not (values.keys() - set(required + optional)), message)
    if action == "check-install-log":
        return check_install_log(values["--log"])
    root = Path(values["--root"]).resolve(strict=True)
    if action == "prepare":
        prepare(root, values["--old-ref"], values["--new-ref"], values["--state-file"])
    elif action == "verify":
        verify(root, values.get("--state-file"))
    elif action == "restore-reordered-lockfile":
        restore_lockfile(root)
    else:
        entries, assignments = inventory(root)
        print(f"Patch registry valid: {len(entries)} registration(s), {len(assignments)} application(s).")


if __name__ == "__main__":
    sys.exit(main("prepare-patched-dependencies", run))
