"""Bounded, reviewed test selection bound to every validation input."""
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from lifecycle import ControlError, atomic_write, command, git, contains, invoke, need, object_hash, read_state, stage, tip


def sha256(value):
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


def normalized(file):
    return re.sub(r"^(?:\./)+", "", file)


def related(test, files):
    return any(Path(test).parent == Path(file).parent and re.search(r"^" + re.escape(Path(file).stem) + r"(?:\.|-).*\.test\.|^" + re.escape(Path(file).stem) + r"\.test\.", Path(test).name) for file in files)


def excluded(root, file):
    source = (Path(root) / file).read_text()
    if re.search(r'''(^|[^\w$])(?:from\s+|require\s*\(\s*|import\s*(?:\(\s*)?)["']node:test["']''', source):
        return "node-test-runner"
    for pattern, reason in [(r"\.real\.", "real-provider"), (r"\.local\.", "local-resource"), (r"\.e2e\.test\.", "e2e-daemon"), (r"\.browser\.test\.", "browser"), (r"^packages/cli/tests/", "cli-script-runner")]:
        if re.search(pattern, file):
            return reason
    if file.startswith("packages/app/") and not re.match(r"packages/app/src/.*\.test\.tsx?$", file) and file != "packages/app/native-release-version.test.ts":
        return "outside-app-unit-include"
    return None if re.search(r"\.test\.(?:[cm]?[jt]sx?)$", file) else "unsupported-vitest-extension"


def neighbors(root, file):
    directory = Path(root) / Path(file).parent
    return [(Path(file).parent / entry.name).as_posix() for entry in directory.iterdir() if entry.is_file()] if directory.exists() else []


def direct_source(root, file):
    stem = re.sub(r"\.(?:posix\.|windows-shell\.)?test\..*$", "", Path(file).name)
    return next((source for source in neighbors(root, file) if Path(source).name.startswith(stem + ".") and ".test." not in source), None)


def runner(root, file):
    segments = file.split("/")
    cwd, project, argument = ".", "", file
    if segments[0] == "packages" and len(segments) > 2:
        workspace = "/".join(segments[:2])
        if any((Path(root) / workspace / f"vitest.config.{ext}").exists() for ext in ["ts", "mts", "js", "mjs"]):
            cwd, argument = workspace, "/".join(segments[2:])
            project = "unit" if cwd == "packages/app" else ""
    return dict(cwd=cwd, project=project, arg=argument, key=cwd + "\x1c" + project, label=cwd + ("?project=" + project if project else ""))


def selection(directory, tree, applicable):
    file = directory / "capability-test-selection.tsv"
    if len(applicable) <= 32:
        return applicable, file, "none", {}
    set_hash = sha256("".join(f"{test['file']}\t{int(test['direct'])}\t{test['runner']['label']}\n" for test in applicable))
    if not file.exists():
        atomic_write(file, f"# Bind every candidate to run or skip. Direct tests must run; every decision needs a reviewed explanation.\nselection-version\t1\ncandidate-tree\t{tree}\napplicable-set\t{set_hash}\n" + "".join(f"test\t{test['file']}\tTODO\tTODO\n" for test in applicable))
        stage(f"integration:capability-tests selection-required={len(applicable)} limit=32")
        need(False, f"{len(applicable)} applicable candidate tests exceed the automatic selection limit 32; review {file} in this operation, mark every row run or skip with a reason, keep every direct test as run, then retry the same request")
    headers, decisions = {}, {}
    by_file = {test["file"]: test for test in applicable}
    for line in file.read_text().splitlines():
        if not line or line.startswith("#"):
            continue
        fields = line.split("\t")
        if fields[0] != "test":
            need(len(fields) == 2 and fields[0] in ["selection-version", "candidate-tree", "applicable-set"] and fields[0] not in headers, "malformed capability test selection header")
            headers[fields[0]] = fields[1]
            continue
        need(len(fields) == 4 and fields[1] in by_file, "capability test selection contains an unknown or malformed row")
        _, target, action, explanation = fields
        need(target not in decisions, f"capability test selection repeats {target}")
        need(action in ["run", "skip"], f"capability test selection must mark {target} as run or skip")
        need(explanation.strip() not in ["", "TODO"], f"capability test selection requires a reviewed explanation for {target}")
        need(action != "skip" or not by_file[target]["direct"], f"direct capability test cannot be skipped: {target}")
        decisions[target] = dict(action=action, explanation=explanation.strip())
    need(headers == {"selection-version": "1", "candidate-tree": tree, "applicable-set": set_hash}, "capability test selection does not match the frozen candidate tree and complete applicable set")
    for test in applicable:
        need(test["file"] in decisions, f"capability test selection is missing {test['file']}")
    return [test for test in applicable if decisions[test["file"]]["action"] == "run"], file, sha256(file.read_bytes()), decisions


def collect(root, operation, target_before):
    relevant, conflicts, tests, excluded_tests = set(), set(), {}, {}
    def add(file, reason, direct=False):
        file = normalized(file)
        if ".test." not in file or not (Path(root) / file).exists():
            return
        category = excluded(root, file)
        target = excluded_tests if category else tests
        test = target.setdefault(file, dict(file=file, reasons={}, direct=False))
        test["reasons"][f"{category}:{reason}" if category else reason] = True
        test["direct"] |= direct
    for file in sorted(operation["directory"].glob("conflict-*.env"), key=lambda file: os.fsencode(file.name)):
        if not re.fullmatch(r"conflict-(sync|overlay)-\d+\.env", file.name):
            continue
        snapshot = read_state(file)
        phase, index = snapshot["conflict_phase"], snapshot["conflict_index"]
        need(snapshot["conflict_version"] == "1" and file.name == f"conflict-{phase}-{index}.env", "invalid conflict snapshot")
        relevant.update(map(normalized, snapshot["conflict_paths"]))
        conflicts.update(map(normalized, snapshot["conflict_paths"]))
        source = snapshot["conflict_source"]
        base = command(root, "git", ["merge-base", operation["operation_main"], source], allow_failure=True).stdout.strip()
        ranges = [(base, source, f"conflict-source-range:{phase}:{index}"), (operation["operation_base_before"] if phase == "sync" else source, operation["operation_main"], f"conflict-upstream-range:{phase}:{index}")]
        for start, end, reason in ranges:
            if start:
                for test in git(root, "diff", "--name-only", f"{start}..{end}", "--", ":(glob)**/*.test.*").splitlines():
                    if related(normalized(test), conflicts):
                        add(test, reason)
    for index, branch in enumerate(operation["operation_branches"]):
        dependencies = operation["operation_dependencies"][index]
        if not dependencies:
            continue
        for name in [branch, *filter(None, (name.strip() for name in dependencies.split(",")))]:
            head = tip(root, name)
            if target_before and contains(root, head, target_before):
                continue
            base = command(root, "git", ["merge-base", target_before or operation["operation_main"], head], allow_failure=True).stdout.strip() or git(root, "merge-base", operation["operation_main"], head)
            changes = list(map(normalized, git(root, "diff", "--name-only", f"{base}..{head}").splitlines()))
            sources = [file for file in changes if ".test." not in file]
            relevant.update(sources)
            for test in (file for file in changes if ".test." in file):
                source = direct_source(root, test)
                if related(test, sources) or source:
                    add(test, f"dependency-range:{name}")
                    if source:
                        relevant.add(source)
    for file in sorted(relevant, key=os.fsencode):
        if ".test." in file:
            add(file, f"direct:{file}", True)
            continue
        stem = Path(file).stem
        for test in sorted(neighbors(root, file), key=os.fsencode):
            name = Path(test).name
            if not name.startswith(stem) or ".test." not in name:
                continue
            if any(name.startswith(stem + suffix) for suffix in [".test.", ".posix.test.", ".windows-shell.test."]):
                add(test, f"direct:{file}", True)
            elif excluded(root, test):
                add(test, f"neighbor:{file}")
    return sorted(relevant, key=os.fsencode), [tests[file] for file in sorted(tests, key=os.fsencode)], [excluded_tests[file] for file in sorted(excluded_tests, key=os.fsencode)]


def select_tests(root, operation, target_before, platform):
    relevant, tests, excluded_tests = collect(root, operation, target_before)
    windows = bool(re.match(r"MINGW|MSYS|CYGWIN", platform))
    for test in tests:
        test["runner"] = runner(root, test["file"])
        test["applicable"] = windows if ".windows-shell.test." in test["file"] else not (windows and ".posix.test." in test["file"])
    applicable = [test for test in tests if test["applicable"]]
    tree = tip(root, "HEAD^{tree}")
    chosen, selection_file, selection_hash, decisions = selection(operation["directory"], tree, applicable)
    return SimpleNamespace(relevant=relevant, tests=tests, excluded=excluded_tests, applicable=applicable,
                           chosen=chosen, file=selection_file, digest=selection_hash, decisions=decisions)


def batches_for(tests):
    groups = {}
    for test in tests:
        groups.setdefault(test["runner"]["key"], []).append(test)
    return [group[index:index + 8] for group in groups.values() for index in range(0, len(group), 8)]


def run_batches(root, batches, on_failure=None):
    for index, tests in enumerate(batches):
        run = tests[0]["runner"]
        args = ["exec", "--", "vitest", "run", *(["--project", run["project"]] if run["project"] else []), *(test["runner"]["arg"] for test in tests), "--bail=1"]
        stage(f"integration:capability-tests:batch-{index + 1}:start")
        status = invoke(Path(root) / run["cwd"], "npm", args, dict(LC_ALL="C", LANG="C", LANGUAGE="C"))
        stage(f"integration:capability-tests:batch-{index + 1}:end exit={status}")
        if status:
            if on_failure:
                on_failure()
            need(False, f"candidate capability tests failed with exit {status} in batch {index + 1}")


def run_candidate_tests(root, control, operation, target_before, bridge, on_failure):
    if not operation:
        return
    platform = os.environ.get("PASEO_TEST_PLATFORM") or command(root, "uname", ["-s"]).stdout.strip()
    plan = select_tests(root, operation, target_before, platform)
    if not plan.relevant:
        return
    tree = tip(root, "HEAD^{tree}")
    node, npm = (command(root, program, ["--version"]).stdout.strip() for program in ["node", "npm"])
    toolchain = bridge("hashToolchain", dict(root=str(root), nodeVersion=node, npmVersion=npm))
    dependencies = bridge("hashDependencyInputs", str(root))
    try:
        outputs = bridge("hashOutputs", str(root))
    except ControlError:
        outputs = "missing"
    inventory = ["rebuild-rw-main.sh", "rw-conflict-evidence.sh", "rebuild_rw_main.py", "rw_conflict_evidence.py", "candidate_tests.py", "lifecycle.py", "build-state.mjs", "build-state-bridge.mjs"]
    executor = sha256("".join(command(control, "git", ["show", f"{operation['operation_control']}:dwyanewang/{file}"]).stdout for file in inventory))
    batches = batches_for(plan.chosen)
    audit = [
        f"candidate\t{tree}", "locale\tLC_ALL=C LANG=C LANGUAGE=C",
        f"platform\t{platform}", f"node\t{node}", f"npm\t{npm}",
        f"toolchain\t{toolchain}", f"dependencies\t{dependencies}",
        f"outputs\t{outputs}", f"executor\t{executor}", "batch-size\t8",
        f"applicable-tests\t{len(plan.applicable)}", f"selected-tests\t{len(plan.chosen)}",
        f"selection-file\t{plan.file}", f"selection-hash\t{plan.digest}",
    ]
    audit.extend(f"path\t{file}" for file in plan.relevant)
    for test in plan.tests:
        audit.append(f"candidate-test\t{test['file']}\t{int(test['applicable'])}\t{';'.join(test['reasons'])}\t{int(test['direct'])}\t{test['runner']['label']}\t{test['runner']['arg']}")
    for test in plan.excluded:
        reason = ";".join(test["reasons"])
        audit.extend([f"excluded-test\t{test['file']}\t{reason}", f"coverage-gap\t{test['file']}\texcluded:{reason}"])
    for test in plan.tests:
        if not test["applicable"]:
            audit.append(f"coverage-gap\t{test['file']}\tplatform:{platform}")
        decision = plan.decisions.get(test["file"])
        if decision and decision["action"] == "skip":
            audit.append(f"coverage-gap\t{test['file']}\treviewed-skip:{decision['explanation']}")
    audit.extend(f"batch-test\t{index + 1}\t{test['file']}\t{test['runner']['arg']}" for index, tests in enumerate(batches) for test in tests)
    file = operation["directory"] / "capability-tests.tsv"
    atomic_write(file, "\n".join(audit) + "\n")
    if not plan.chosen:
        print("No related candidate tests were found; recording the coverage gap and relying on reviewed evidence plus readiness.")
        stage("integration:capability-tests gap=no-related-tests")
        return
    input_hash = object_hash(root, file.read_bytes())
    passed = operation["directory"] / "capability-tests.pass"
    if passed.exists() and passed.read_text().strip() == input_hash:
        print("Reusing candidate capability tests for identical source, platform, toolchain, dependency, dist, and executor inputs.")
        stage(f"integration:capability-tests reuse=1 count={len(plan.chosen)}")
        return
    run_batches(root, batches, on_failure)
    need(git(root, "status", "--porcelain") == "", "candidate capability tests left tracked or untracked changes")
    atomic_write(passed, input_hash + "\n")


if __name__ == "__main__":
    root = Path.cwd()
    files = json.load(sys.stdin)
    need(isinstance(files, list), "expected a JSON list of candidate tests")
    tests = []
    for file in files:
        path = Path(file)
        need(not path.is_absolute() and ".." not in path.parts and (root / file).is_file(), f"invalid test path: {file}")
        run = runner(root, file)
        need(not run["arg"].startswith("-") and not excluded(root, file), f"invalid test: {file}")
        tests.append(dict(file=file, runner=run))
    print(f"Running {len(tests)} selected candidate tests.", flush=True)
    run_batches(root, batches_for(tests))
