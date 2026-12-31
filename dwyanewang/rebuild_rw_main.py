"""Assemble frozen rw-main inputs, validate a candidate, and publish recoverably."""
import json
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from candidate_tests import excluded, run_candidate_tests, select_tests
from lifecycle import (
    BUILD_BRANCH, RESERVED_BRANCHES, ControlError, atomic_write, clean, clean_branch, command, contains, emit,
    frozen_inputs, git, interrupt, invoke, load_operation, lock, main, need,
    object_hash, prefixed, read_state, remove_worktree, same_repository, stage,
    state_text, tip, worktree_for, write_state,
)
from rw_conflict_evidence import accept_review, snapshot_conflict, supported_conflict, validate_conflict, validate_review


def options(argv):
    names = {"--build-root": "root", "--base-candidate": "base_candidate", "--assembled-candidate": "assembled", "--frozen-main": "frozen", "--run-id": "run_id", "--parent-operation": "parent", "--lock-fd": "lock", "--operation-status": "status", "--abort-operation": "abort", "--confirm-operation": "confirm"}
    values = dict.fromkeys(names.values(), "")
    values.update(dry=False, push=False, actions=False)
    index = 0
    while index < len(argv):
        flag = argv[index]
        if flag in ["--help", "-h"]:
            print("Usage: bash dwyanewang/rebuild-rw-main.sh --build-root PATH [options]\n" + "\n".join(names) + "\n--dry-run\n--push\n--github-actions")
            return None
        if flag == "--github-actions":
            values["actions"] = values["push"] = True
            index += 1
            continue
        if flag in ["--dry-run", "--push"]:
            values["dry" if flag == "--dry-run" else "push"] = True
            index += 1
            continue
        need(flag in names and index + 1 < len(argv), f"Unknown argument or missing value: {flag}", 2)
        need(not values[names[flag]], f"{flag} may only be specified once.", 2)
        values[names[flag]] = argv[index + 1]
        index += 2
    opt = SimpleNamespace(**values)
    need(opt.root, "--build-root is required.", 2)
    need(not (opt.dry and opt.push), "--dry-run and --push cannot be used together.", 2)
    need(not opt.actions or (opt.run_id and opt.frozen and not opt.assembled), "--github-actions requires a frozen request and run ID", 2)
    for value, pattern, message in [(opt.frozen, r"[0-9a-f]{40}", "invalid frozen main"), (opt.run_id, r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}", "invalid run ID"), (opt.lock, r"\d+", "invalid lock fd")]:
        need(not value or re.fullmatch(pattern, value), message, 2)
    controls = list(filter(None, [opt.status, opt.abort, opt.confirm]))
    need(len(controls) <= 1 and not (controls and opt.assembled), "Operation control options are mutually exclusive.", 2)
    need(not controls or not any([opt.base_candidate, opt.frozen, opt.run_id, opt.parent, opt.dry, opt.push]), "operation control cannot be combined with rebuild inputs or publication options")
    return opt


def reviewed_overlays(control, main_head):
    manifest = Path(control) / "dwyanewang/rw-main-branches.txt"
    need(manifest.is_file(), f"missing manifest: {manifest}")
    entries, seen = [], set()
    for line in manifest.read_text().splitlines():
        name = line.split("#", 1)[0].strip()
        if not name:
            continue
        need(command(control, "git", ["check-ref-format", "--branch", name], allow_failure=True).returncode == 0, f"invalid branch in manifest: {name}")
        need(name not in seen, f"duplicate branch in manifest: {name}")
        need(name not in RESERVED_BRANCHES, f"manifest contains a reserved branch: {name}")
        head = tip(control, "refs/heads/" + name)
        need(head, f"missing local branch from manifest: {name}")
        reviewed_main = re.search(r"#\s*reviewed-main:([0-9a-f]{40})(?:\s|$)", line)
        reviewed_head = re.search(r"#\s*reviewed-head:([0-9a-f]{40})(?:\s|$)", line)
        need(reviewed_main, f"missing or malformed reviewed-main metadata for {name}")
        need(reviewed_head, f"missing or malformed reviewed-head metadata for {name}")
        need(reviewed_main[1] == main_head, f"{name} has not been reviewed against main {main_head} (manifest: {reviewed_main[1]})")
        need(reviewed_head[1] == head, f"{name} head {head} has not completed semantic review (manifest: {reviewed_head[1]})")
        dependencies = re.search(r"#\s*depends-on:([^#\s]+)", line)
        entries.append(dict(name=name, head=head, dependencies=dependencies[1] if dependencies else ""))
        seen.add(name)
    return manifest, entries


class Rebuild:
    def __init__(self, opt):
        self.opt, self.root = opt, Path(opt.root).resolve(strict=True)
        self.control = Path(git(Path(__file__).parent, "rev-parse", "--show-toplevel"))
        need(Path(git(self.root, "rev-parse", "--show-toplevel")).resolve() == self.root, "--build-root must name the worktree root")
        same_repository(self.control, self.root)
        self.index = self.root / ".dev/rw-main-operation"
        self.operation, self.temporary = None, []

    def bridge(self, method, args):
        result = command(self.control, "node", [Path(self.bridge_directory.name) / "build-state-bridge.mjs"], input=json.dumps(dict(method=method, args=args)))
        return json.loads(result.stdout)

    def progress(self):
        return read_state(self.operation["directory"] / "progress.env")

    def write_progress(self, phase, index, base="", remote=0, local=0):
        write_state(self.operation["directory"] / "progress.env", prefixed("rw_main_operation_", phase=phase, index=index, base_head=base, remote_published=remote, local_published=local))

    def finish(self, result):
        if self.operation:
            remove_worktree(self.control, self.operation)
            if self.index.exists() and self.index.read_text().strip() == self.operation["request"]:
                self.index.unlink()
            atomic_write(self.operation["directory"] / "result", f"{result} {int(time.time())}\n")

    def control_operation(self):
        opt = self.opt
        op = self.operation = load_operation(self.root, opt.status or opt.abort or opt.confirm, "main")
        state = self.progress()
        need(op.get("rw_main_operation_version") == "1" and op["operation_build_root"] == str(self.root), "operation request does not belong to this build root")
        candidate = ""
        if Path(op["operation_worktree"]).exists():
            same_repository(self.root, op["operation_worktree"])
            candidate = tip(op["operation_worktree"], "HEAD")
            need(git(op["operation_worktree"], "symbolic-ref", "--quiet", "--short", "HEAD") == op["operation_branch_name"], "operation worktree branch does not match its request")
        local = bool(candidate and tip(self.root, "refs/heads/rw-base") == state.get("rw_main_operation_base_head") and tip(self.root, "refs/heads/rw-main") == candidate)
        result_file = op["directory"] / "result"
        result = result_file.read_text().split()[0] if result_file.exists() else ""
        if opt.status:
            emit(
                PASEO_RW_MAIN_OPERATION=op["request"],
                PASEO_RW_MAIN_OPERATION_WORKTREE=op["operation_worktree"],
                PASEO_RW_MAIN_OPERATION_PHASE=state.get("rw_main_operation_phase", "unknown"),
                PASEO_RW_MAIN_OPERATION_INDEX=state.get("rw_main_operation_index", "unknown"),
                PASEO_RW_MAIN_OPERATION_ACTIVE=int(self.index.exists() and self.index.read_text().strip() == op["request"]),
                PASEO_RW_MAIN_OPERATION_RESULT=result or "pending",
                PASEO_RW_MAIN_OPERATION_LOCAL_PUBLISHED=int(local),
            )
            emit(**{"PASEO_RW_MAIN_OPERATION_" + key.upper(): op[field] for key, field in [("main", "operation_main"), ("base", "operation_base_before"), ("target", "operation_target_before"), ("control", "operation_control"), ("run_id", "operation_run_id"), ("parent", "operation_parent_request")]})
            conflict = read_state(op["directory"] / "conflict.env")
            if conflict:
                emit(PASEO_RW_MAIN_CONFLICT_PHASE=conflict["conflict_phase"], PASEO_RW_MAIN_CONFLICT_PATHS=" ".join(conflict["conflict_paths"]))
            return
        if opt.confirm:
            need(result != "aborted", "aborted operation cannot be confirmed")
            need(state.get("rw_main_operation_local_published") == "1" and local, "operation has not completed local publication")
            need(op["operation_push"] != "1" or state.get("rw_main_operation_remote_published") == "1", "operation has not completed remote publication")
            self.finish("completed")
            print("Confirmed rw-main ready state and cleaned up the operation.")
        else:
            need(result != "completed", "published/completed operation cannot be aborted")
            need(state.get("rw_main_operation_phase") not in ["publishing", "awaiting-ready"], "publication may have started; resume finalization instead of aborting")
            need(state.get("rw_main_operation_remote_published", "0") == "0" and state.get("rw_main_operation_local_published", "0") == "0" and not local, "published operation cannot be aborted; resume finalization instead")
            self.finish("aborted")
            print("Aborted rw-main operation.")

    def initialize(self):
        need(git(self.control, "symbolic-ref", "--quiet", "--short", "HEAD") == "chore/build-paseo", "control worktree must be on chore/build-paseo")
        clean(self.control)
        clean(self.root)
        self.starting_branch, self.starting_head = git(self.root, "symbolic-ref", "--quiet", "--short", "HEAD"), tip(self.root, "HEAD")
        self.control_head, self.main = tip(self.control, "HEAD"), tip(self.root, "refs/heads/main")
        need(self.main, "missing local branch: main")
        if self.opt.frozen:
            frozen_inputs(self.root, self.opt.frozen)
        else:
            for ref in ["refs/remotes/upstream/main", "refs/remotes/origin/main"]:
                mirror = tip(self.root, ref)
                need(not mirror or mirror == self.main, f"main differs from {ref}; synchronize main first")
        self.base_before, self.target_before = tip(self.root, "refs/heads/rw-base"), tip(self.root, "refs/heads/rw-main")
        need(self.opt.base_candidate or self.base_before, "missing local rw-base; promote the first persistent feature before rebuilding")
        self.manifest, self.overlays = reviewed_overlays(self.control, self.main)
        if self.opt.frozen:
            frozen_inputs(self.root, self.opt.frozen, [(entry["name"], entry["head"]) for entry in self.overlays])
        if self.opt.actions:
            need(self.control != self.root, "GitHub builds require a separate product worktree")
            need((self.control / ".github/workflows/build-paseo.yml").is_file(), "missing Paseo build workflow")
            if not self.index.exists():
                for name, local in [("rw-base", self.base_before), ("rw-main", self.target_before)]:
                    remote = tip(self.root, "refs/remotes/origin/" + name)
                    need(not remote or remote == local, f"{name} differs from origin/{name}; reconcile the product branches before building")
            return
        helper_specs = [
            ("patched", "PASEO_PATCHED_DEPENDENCIES_HELPER", "prepare-patched-dependencies.mjs"),
            ("install", "PASEO_DEPENDENCY_INSTALL_STATE_HELPER", "dependency-install-state.mjs"),
            ("router", "PASEO_EXPO_ROUTER_TYPES_HELPER", "refresh-expo-router-types.mjs"),
        ]
        self.helpers = {name: Path(os.environ.get(variable, self.control / "dwyanewang" / file)) for name, variable, file in helper_specs}
        for name, helper in self.helpers.items():
            need(helper.is_file(), f"missing {name} helper: {helper}")
        # A supported single-worktree run checks out product trees without config files.
        self.bridge_directory = tempfile.TemporaryDirectory(prefix="paseo-lifecycle-state-")
        snapshot = Path(self.bridge_directory.name)
        for file in (self.control / "dwyanewang").iterdir():
            if file.is_file() and file.suffix in [".sh", ".mjs", ".py"]:
                shutil.copyfile(file, snapshot / file.name)
        for name, variable, file in helper_specs:
            if variable not in os.environ:
                self.helpers[name] = snapshot / file

    def target_matches(self, base):
        current = self.target_before
        if not current:
            return False
        for entry in reversed(self.overlays):
            if current == base:
                if not contains(self.root, entry["head"], base):
                    return False
                continue
            parents = git(self.root, "rev-list", "--parents", "-n", "1", current).split()
            if len(parents) == 3 and parents[2] == entry["head"]:
                current = parents[1]
            elif not contains(self.root, entry["head"], current):
                return False
        return current == base

    def create_operation(self):
        opt = self.opt
        fields = dict(rw_main_operation_version=1, **prefixed(
            "operation_",
            created_at=int(time.time()), nonce=str(uuid.uuid4()),
            build_root=str(self.root), control=self.control_head, main=self.main,
            base_before=self.base_before, target_before=self.target_before,
            remote_base_before=tip(self.root, "refs/remotes/origin/rw-base"),
            remote_target_before=tip(self.root, "refs/remotes/origin/rw-main"),
            base_input=opt.base_candidate,
            manifest_oid=object_hash(self.root, self.manifest.read_bytes()),
            run_id=opt.run_id, parent_request=opt.parent,
            dry_run=int(opt.dry), push=int(opt.push), github_actions=int(opt.actions),
            rerere_setting=command(self.control, "git", [
                "config", "--local", "--get", "rerere.enabled",
            ], allow_failure=True).stdout.strip(),
            branches=[entry["name"] for entry in self.overlays],
            heads=[entry["head"] for entry in self.overlays],
            dependencies=[entry["dependencies"] for entry in self.overlays],
        ))
        token = object_hash(self.root, state_text(fields))
        directory = self.root.parent / ".paseo-rw-main-operations" / token
        need(not directory.exists(), f"operation already exists without an active index: {directory}")
        directory.mkdir(parents=True)
        request = directory / (token + ".env")
        write_state(request, fields, 0o400)
        write_state(directory / "meta.env", dict(operation_branch_name="rw-main-operation-" + token, operation_worktree=str(directory / "worktree")), 0o400)
        atomic_write(self.index, str(request) + "\n")
        self.operation = load_operation(self.root, request, "main")
        self.write_progress("sync", 0)
        if not fields["operation_rerere_setting"]:
            git(self.root, "config", "--local", "rerere.enabled", "false")
        stage(f"integration:operation-created run={opt.run_id or 'standalone'}")

    def verify_operation(self):
        op, opt, state = self.operation, self.opt, self.progress()
        need(op.get("rw_main_operation_version") == "1", "unsupported operation request version")
        need(op.get("operation_github_actions", "0") == str(int(opt.actions)), "operation build mode changed")
        publishing = state["rw_main_operation_phase"] in ["publishing", "awaiting-ready"]
        expected = tip(op["operation_worktree"], "HEAD") if Path(op["operation_worktree"]).exists() else ""
        for field, actual, message in [("build_root", str(self.root), "operation build root does not match"), ("control", self.control_head, "control HEAD moved since operation creation"), ("main", self.main, "main moved since operation creation"), ("run_id", opt.run_id, "operation run identity does not match"), ("parent_request", opt.parent, "operation parent identity does not match"), ("dry_run", str(int(opt.dry)), "operation publication intent changed"), ("push", str(int(opt.push)), "operation publication intent changed"), ("base_input", opt.base_candidate, "operation base candidate changed"), ("manifest_oid", object_hash(self.root, self.manifest.read_bytes()), "overlay manifest changed since operation creation")]:
            need(op["operation_" + field] == actual, message)
        for branch, before, after in [("rw-base", op["operation_base_before"], state["rw_main_operation_base_head"]), ("rw-main", op["operation_target_before"], expected)]:
            current = tip(self.root, "refs/heads/" + branch)
            need(current == before or (publishing and after and current == after), f"{branch} moved since operation creation or to an unexpected value during publication")
        need(op["operation_branches"] == [entry["name"] for entry in self.overlays] and op["operation_heads"] == [entry["head"] for entry in self.overlays] and op["operation_dependencies"] == [entry["dependencies"] for entry in self.overlays], "overlay order or dependency metadata changed")
        self.base_before, self.target_before = op["operation_base_before"], op["operation_target_before"]

    def record(self, kind, phase, index, **values):
        prefix = {"completed": "completed_merge_", "intent": "merge_intent_", "noop": "noop_merge_"}[kind]
        write_state(self.operation["directory"] / f"merge-{kind}-{phase}-{index}.env", prefixed(prefix, phase=phase, index=index, **values), 0o400)

    def completed_merge(self, phase, index, ours, theirs, commit):
        self.record("completed", phase, index, ours=ours, theirs=theirs, commit=commit, tree=tip(self.operation["operation_worktree"], commit + "^{tree}"))

    def clean_merge_tree(self, ours, theirs):
        result = command(self.operation["operation_worktree"], "git", ["merge-tree", "--write-tree", ours, theirs], allow_failure=True)
        tree = result.stdout.splitlines()[0] if result.stdout else ""
        need(result.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}", tree), "cannot reconstruct the expected clean merge tree from frozen parents")
        return tree

    def check_commit(self, commit, ours, theirs, tree):
        root = self.operation["operation_worktree"]
        parents = git(root, "rev-list", "--parents", "-n", "1", commit).split()
        need(parents == [commit, ours, theirs], "merge intent parent mismatch")
        need(tip(root, commit + "^{tree}") == tree, "merge intent tree mismatch")

    def pause_conflict(self, phase, index, source):
        op = self.operation
        need(supported_conflict(op["operation_worktree"]), f"unsupported or non-text conflict while merging {phase}")
        snapshot_conflict(op, phase, index, source, self.control, "main")
        self.write_progress("conflict", index, self.progress().get("rw_main_operation_base_head", ""))
        emit(PASEO_RW_MAIN_OPERATION=op["request"], PASEO_RW_MAIN_OPERATION_WORKTREE=op["operation_worktree"], PASEO_PREFLIGHT_STATUS="integration-conflict", PASEO_RW_MAIN_CONFLICT_PHASE=phase)
        print(f"Resolve, git add, complete {op['directory'] / 'conflict-review.tsv'}, then rerun the original command.")
        raise ControlError("integration conflict", 6)

    def recover_merge(self, phase, index, theirs):
        op, root = self.operation, self.operation["operation_worktree"]
        current = tip(root, "HEAD")
        noop = read_state(op["directory"] / f"merge-noop-{phase}-{index}.env")
        if noop:
            need(noop["noop_merge_phase"] == phase and int(noop["noop_merge_index"]) == index and noop["noop_merge_source"] == theirs and noop["noop_merge_reason"] == "source-already-in-prefix" and noop["noop_merge_head"] == current and contains(root, theirs, current), "no-op merge record does not match its frozen prefix")
            return True
        done = read_state(op["directory"] / f"merge-completed-{phase}-{index}.env")
        if done:
            need(done["completed_merge_phase"] == phase and int(done["completed_merge_index"]) == index and done["completed_merge_theirs"] == theirs and done["completed_merge_commit"] == current, "completed merge record does not match its frozen step")
            self.check_commit(current, done["completed_merge_ours"], theirs, done["completed_merge_tree"])
            return True
        file = op["directory"] / f"merge-intent-{phase}-{index}.env"
        intent = read_state(file)
        if not intent:
            return False
        need(intent["merge_intent_phase"] == phase and int(intent["merge_intent_index"]) == index and intent["merge_intent_theirs"] == theirs, "merge intent does not match its frozen step")
        tree, ours = intent["merge_intent_tree"], intent["merge_intent_ours"]
        if current == ours:
            merge_head = tip(root, "MERGE_HEAD")
            if not merge_head:
                need(git(root, "status", "--porcelain") == "" and not tree, "merge intent has changes without a merge state")
                file.unlink()
                return False
            need(merge_head == theirs, "merge intent parent mismatch")
            if git(root, "ls-files", "-u"):
                self.pause_conflict(phase, index, theirs)
            staged, expected = git(root, "write-tree"), self.clean_merge_tree(ours, theirs)
            need(staged == expected and (not tree or staged == tree), "merge intent tree mismatch")
            tree = tree or expected
            self.record("intent", phase, index, ours=ours, theirs=theirs, tree=tree, message=intent["merge_intent_message"])
            git(root, "-c", "core.hooksPath=/dev/null", "commit", "--no-verify", "--no-edit")
            current = tip(root, "HEAD")
        tree = tree or self.clean_merge_tree(ours, theirs)
        self.check_commit(current, ours, theirs, tree)
        self.completed_merge(phase, index, ours, theirs, current)
        return True

    def merge(self, phase, index, theirs, message):
        root = self.operation["operation_worktree"]
        ours, point = tip(root, "HEAD"), f"{phase}:{index}"
        if contains(root, theirs, ours):
            self.record("noop", phase, index, head=ours, source=theirs, reason="source-already-in-prefix")
            return
        self.record("intent", phase, index, ours=ours, theirs=theirs, tree="", message=message)
        status = invoke(root, "git", ["-c", "core.hooksPath=/dev/null", "-c", "rerere.enabled=false", "-c", "rerere.autoupdate=false", "merge", "--no-verify", "--no-commit", "--no-ff", "--no-edit", "-m", message, theirs], dict(GIT_MERGE_AUTOEDIT="no"))
        if status:
            self.pause_conflict(phase, index, theirs)
        interrupt("PASEO_TEST_INTERRUPT_AFTER_MERGE_BEFORE_TREE_INTENT", point, 90)
        if not tip(root, "MERGE_HEAD"):
            need(contains(root, theirs, ours), "merge returned without a commit state")
            self.record("noop", phase, index, head=ours, source=theirs, reason="source-already-in-prefix")
            return
        self.record("intent", phase, index, ours=ours, theirs=theirs, tree=git(root, "write-tree"), message=message)
        git(root, "-c", "core.hooksPath=/dev/null", "commit", "--no-verify", "--no-edit")
        after = tip(root, "HEAD")
        need(after != ours, "merge produced no commit")
        interrupt("PASEO_TEST_INTERRUPT_AFTER_MERGE_COMMIT_BEFORE_RECORD", point, 91)
        self.completed_merge(phase, index, ours, theirs, after)
        interrupt("PASEO_TEST_INTERRUPT_AFTER_MERGE", point, 91)

    def resume_conflict(self):
        op, root = self.operation, self.operation["operation_worktree"]
        snapshot = read_state(op["directory"] / "conflict.env")
        point = f"{snapshot['conflict_phase']}:{snapshot['conflict_index']}"
        current, tree = tip(root, "HEAD"), tip(root, "HEAD^{tree}")
        resolved = op["directory"] / "resolved-tree"
        committed = git(root, "rev-list", "--parents", "-n", "1", current).split() == [current, snapshot["conflict_ours"], snapshot["conflict_theirs"]] and resolved.exists() and resolved.read_text().strip() == tree
        if committed:
            validate_review(op, snapshot, tree)
            accept_review(op, snapshot, tree)
        else:
            validate_conflict(op, "main")
            git(root, "-c", "core.hooksPath=/dev/null", "commit", "--no-verify", "--no-edit")
            current = tip(root, "HEAD")
        self.completed_merge(snapshot["conflict_phase"], int(snapshot["conflict_index"]), snapshot["conflict_ours"], snapshot["conflict_theirs"], current)
        if not committed:
            interrupt("PASEO_TEST_INTERRUPT_AFTER_CONFLICT_COMMIT", point, 93)
        suffix = point.replace(":", "-")
        archival = [("conflict-review.tsv", f"conflict-review-{suffix}.tsv"), ("conflict-ls-files-u.txt", f"conflict-index-{suffix}.txt"), ("conflict-review-required.tsv", f"conflict-review-required-{suffix}.tsv"), ("resolved-tree", f"resolved-tree-{suffix}"), ("conflict-review-accepted.env", f"conflict-review-accepted-{suffix}.env"), ("conflict.env", f"conflict-{suffix}.env")]
        for index, (source, target) in enumerate(archival):
            atomic_write(op["directory"] / target, (op["directory"] / source).read_bytes())
            if index == 0:
                interrupt("PASEO_TEST_INTERRUPT_DURING_CONFLICT_ARCHIVE", point, 98)
        base = current if snapshot["conflict_phase"] == "sync" else self.progress()["rw_main_operation_base_head"]
        self.write_progress("assembling", 0 if snapshot["conflict_phase"] == "sync" else int(snapshot["conflict_index"]) + 1, base)
        interrupt("PASEO_TEST_INTERRUPT_AFTER_CONFLICT_PROGRESS", point, 99)
        for source, _ in archival:
            (op["directory"] / source).unlink(missing_ok=True)

    def assemble(self):
        op = self.operation
        self.verify_operation()
        state = self.progress()
        if state["rw_main_operation_phase"] in ["assembled", "publishing", "awaiting-ready"]:
            self.base_head, self.candidate = state["rw_main_operation_base_head"], tip(op["operation_worktree"], "HEAD")
            return
        if state["rw_main_operation_phase"] == "conflict":
            self.resume_conflict()
        state = self.progress()
        root = op["operation_worktree"]
        if state["rw_main_operation_phase"] == "sync":
            start = op["operation_base_input"] or op["operation_base_before"]
            need(start, "operation has no base input")
            if not Path(root).exists():
                git(self.control, "worktree", "add", "--quiet", "-b", op["operation_branch_name"], root, start)
            if not self.recover_merge("sync", 0, op["operation_main"]) and not contains(root, op["operation_main"], "HEAD"):
                if contains(root, "HEAD", op["operation_main"]):
                    git(root, "merge", "--ff-only", op["operation_main"])
                else:
                    self.merge("sync", 0, op["operation_main"], f"Merge branch 'main' into {op['operation_branch_name']}")
            self.write_progress("assembling", 0, tip(root, "HEAD"))
        state = self.progress()
        for index in range(int(state["rw_main_operation_index"]), len(op["operation_branches"])):
            if not self.recover_merge("overlay", index, op["operation_heads"][index]):
                self.merge("overlay", index, op["operation_heads"][index], f"Merge branch '{op['operation_branches'][index]}' into {op['operation_branch_name']}")
            self.write_progress("assembling", index + 1, state["rw_main_operation_base_head"])
        self.write_progress("assembled", len(op["operation_branches"]), state["rw_main_operation_base_head"])
        self.base_head, self.candidate = state["rw_main_operation_base_head"], tip(root, "HEAD")

    def verify_candidate(self):
        need(tip(self.control, "refs/heads/chore/build-paseo") == self.control_head and (self.control == self.root or tip(self.control, "HEAD") == self.control_head), "control HEAD moved during readiness")
        if self.control != self.root:
            clean(self.control)
        need(tip(self.root, "refs/heads/main") == self.main, "main moved during readiness")
        publishing = self.operation and self.progress()["rw_main_operation_phase"] in ["publishing", "awaiting-ready"]
        for branch, before, after in [("rw-base", self.base_before, self.base_head), ("rw-main", self.target_before, tip(self.root, "HEAD"))]:
            current = tip(self.root, "refs/heads/" + branch)
            need(current == before or (publishing and current == after), f"{branch} moved during readiness")
        for entry in self.overlays:
            need(tip(self.root, entry["name"]) == entry["head"], f"{entry['name']} moved during readiness")
            clean_branch(self.control, entry["name"])
        if self.opt.frozen:
            frozen_inputs(self.root, self.opt.frozen, [(entry["name"], entry["head"]) for entry in self.overlays])

    def timed(self, label, program, args, env=None):
        stage(label + ":start")
        started = time.monotonic()
        status = invoke(self.root, program, args, env)
        stage(f"{label}:end exit={status} elapsed={int(time.monotonic() - started)}s")
        if status:
            raise ControlError(label + " failed", status)

    def ensure_dependencies(self):
        root, helpers = self.root, self.helpers
        self.timed("readiness:patch-registry", "node", [helpers["patched"], "validate", "--root", root])
        status = invoke(root, "node", [helpers["install"], "check", "--root", root])
        if status == 0:
            self.timed("readiness:patch-verify", "node", [helpers["patched"], "verify", "--root", root])
            return
        need(status == 3, "dependency installation check failed")
        refresh, log = root / f".dev/patch-refresh-{os.getpid()}.json", root / f".dev/npm-install-{os.getpid()}.log"
        try:
            self.timed("readiness:install-invalidate", "node", [helpers["install"], "invalidate", "--root", root])
            self.timed("readiness:patch-refresh", "node", [helpers["patched"], "prepare", "--root", root, "--old-ref", self.starting_head, "--new-ref", "HEAD", "--state-file", refresh])
            stage("readiness:npm-install:start")
            result = command(root, "npm", ["install"], allow_failure=True)
            atomic_write(log, result.stdout + result.stderr)
            print(result.stdout, end="")
            print(result.stderr, end="", file=sys.stderr)
            stage(f"readiness:npm-install:end exit={result.returncode}")
            if result.returncode:
                raise ControlError("npm install failed", result.returncode)
            for label, args in [("install-log", ["check-install-log", "--log", log]), ("patch-verify", ["verify", "--root", root, "--state-file", refresh]), ("lockfile-restore", ["restore-reordered-lockfile", "--root", root])]:
                self.timed("readiness:" + label, "node", [helpers["patched"], *args])
            clean(root)
            if invoke(root, "node", [helpers["install"], "record", "--root", root]):
                print("dependency-install: no reusable receipt; a future build will reinstall.", file=sys.stderr)
        finally:
            refresh.unlink(missing_ok=True)
            log.unlink(missing_ok=True)

    def readiness(self):
        file = self.root / ".dev/build-paseo-server-build.env"
        stage("readiness:stamp-check:start")
        stamp = self.bridge("verifyStamp", dict(root=str(self.root), file=str(file), identity="tree", required="readiness"))
        stage(f"readiness:stamp-check:end exit={0 if stamp['matched'] else 1} reason={stamp.get('reason', '')}")
        mode = "trusted-tree-reuse" if stamp["matched"] else "full"
        if stamp["matched"]:
            print(f"Reusing trusted readiness validation for candidate tree {tip(self.root, 'HEAD^{tree}') }.")
        else:
            for label, args in [("format-check", ["run", "format:check"]), ("lint", ["run", "lint"]), ("build-server-deps", ["run", "build:server-deps"]), ("build-app-audio-dep", ["run", "build", "--workspace=@getpaseo/expo-two-way-audio"]), ("typecheck-app-early", ["run", "typecheck", "--workspace=@getpaseo/app"]), ("build-server", ["run", "build", "--workspace=@getpaseo/server"]), ("build-cli", ["run", "build", "--workspace=@getpaseo/cli"]), ("typecheck", ["run", "typecheck"])]:
                self.timed("readiness:" + label, "npm", args)
        clean(self.root)
        try:
            stage("readiness:stamp-write:start")
            self.bridge("writeStamp", dict(root=str(self.root), file=str(file), level="readiness"))
            emit(PASEO_SERVER_BUILD_STAMP_FILE=file)
            stage("readiness:stamp-write:end exit=0")
        except ControlError:
            file.unlink(missing_ok=True)
            print("rebuild-rw-main: could not record the optional readiness stamp; future candidates will run full validation.", file=sys.stderr)
        emit(PASEO_RW_MAIN_VALIDATION_MODE=mode)
        def failed():
            if self.progress()["rw_main_operation_phase"] not in ["publishing", "awaiting-ready"]:
                self.write_progress("validation-failed", len(self.overlays), self.base_head)
        run_candidate_tests(self.root, self.control, self.operation, self.target_before, self.bridge, failed)
        clean(self.root)
        interrupt("PASEO_TEST_INTERRUPT_AFTER_CAPABILITY_CHECKS", "1", 97)

    def request_tests(self, previous):
        tests = set()
        if self.operation:
            plan = select_tests(self.root, self.operation, self.target_before, "Linux")
            tests.update(test["file"] for test in plan.chosen)

        # A repair may change only a helper. Carry forward the regressions that
        # prompted it, even if this merge has fewer (or no) conflicts.
        while previous:
            metadata = json.loads(git(self.control, "log", "-1", "--format=%b", previous))
            if isinstance(metadata, dict):
                if metadata["main"] == self.main:
                    tests.update(metadata["tests"])
                break
            # COMPAT(buildRequest): v0.23.2, pre-metadata requests through 2027-06-30.
            manifest = git(self.control, "show", previous + ":dwyanewang/rw-main-branches.txt")
            if f"reviewed-main:{self.main}" not in manifest:
                break
            tests.update(metadata)
            previous = tip(self.control, previous + "^3")

        # Source-branch repairs happen before the merge operation exists.
        extra = self.root / ".dev/build-paseo-runs" / self.opt.run_id / "source-tests.txt"
        if extra.is_file():
            for file in extra.read_text(encoding="utf-8-sig").splitlines():
                if file.strip():
                    tests.add(file.strip())
        selected = []
        for file in sorted(tests):
            path = Path(file)
            need(not path.anchor and ".." not in path.parts and path.as_posix() == file,
                 f"invalid regression path: {file}")
            if not (self.root / file).is_file() or excluded(self.root, file) or ".windows-shell.test." in file:
                stage(f"integration:capability-tests gap=unavailable-on-linux path={file}")
                continue
            selected.append(file)
        return selected

    def build_request(self, target):
        tag = f"{BUILD_BRANCH}/{self.opt.run_id}/{target}"
        ref = "refs/tags/" + tag
        tree = tip(self.control, self.control_head + "^{tree}")
        request = tip(self.control, ref)
        previous = tip(self.control, "refs/remotes/origin/" + BUILD_BRANCH)
        if request:
            inputs = git(self.control, "show", "-s", "--format=%T %P", request).split()
            need(inputs[:3] == [tree, self.control_head, target] and len(inputs) in (3, 4),
                 "build tag already exists with different inputs")
        else:
            metadata = dict(main=self.main, tests=self.request_tests(previous))
            notes = self.root / ".dev/build-paseo-runs" / self.opt.run_id / "release-notes.md"
            if notes.is_file():
                heading, _, body = notes.read_text(encoding="utf-8-sig").partition("\n")
                need(re.fullmatch(r"personal-v[0-9][0-9A-Za-z.-]*-build\.\d+", heading.strip()) and body.strip(),
                     "release-notes.md requires the previous personal tag on line one and a Markdown summary")
                metadata["release_notes"] = dict(base=heading.strip(), body=body.strip())
            # Keep the two pinned inputs first. The third parent makes the shared
            # Actions branch fast-forward only, including rebuilds of the same product.
            parents = ["-p", self.control_head, "-p", target]
            if previous:
                parents.extend(["-p", previous])
            message = f"{tag}\n\n{json.dumps(metadata)}\n"
            request = command(self.control, "git", ["commit-tree", tree, *parents], input=message.encode()).stdout.decode().strip()
            git(self.control, "tag", "--no-sign", tag, request)
        emit(PASEO_BUILD_TAG=tag, PASEO_BUILD_REQUEST_COMMIT=request, PASEO_BUILD_PRODUCT_COMMIT=target)
        # An interrupted publication can be resumed after another request has run.
        # Never move the trigger backwards or re-trigger a published tag.
        refs = [ref + ":" + ref]
        if not previous or not contains(self.control, request, previous):
            refs.append(request + ":refs/heads/" + BUILD_BRANCH)
        return refs

    def push(self, base, target):
        op = self.operation
        base_lease = op["operation_remote_base_before"] if op else tip(self.root, "refs/remotes/origin/rw-base")
        target_lease = op["operation_remote_target_before"] if op else tip(self.root, "refs/remotes/origin/rw-main")
        refs = [base + ":refs/heads/rw-base", target + ":refs/heads/rw-main"]
        if self.opt.actions:
            refs.extend(self.request_refs)
        git(self.root, "push", "--atomic", "--force-with-lease=refs/heads/rw-base:" + base_lease, "--force-with-lease=refs/heads/rw-main:" + target_lease, "origin", *refs)

    def result(self, rebuilt):
        emit(PASEO_RW_BASE_BEFORE=self.base_before, PASEO_RW_BASE_AFTER=self.base_head, PASEO_RW_BASE_REBUILT=int(self.base_before != self.base_head), PASEO_RW_MAIN_BEFORE=self.target_before, PASEO_RW_MAIN_AFTER=tip(self.root, "refs/heads/rw-main"), PASEO_RW_MAIN_REBUILT=rebuilt)

    def retain_or_finish(self):
        if self.operation and (self.opt.run_id or self.opt.parent):
            emit(PASEO_RW_MAIN_OPERATION=self.operation["request"])
        else:
            self.finish("completed")

    def publish(self):
        op, target = self.operation, tip(self.root, "HEAD")
        if op and self.progress()["rw_main_operation_phase"] != "publishing":
            self.write_progress("publishing", len(self.overlays), self.base_head)
        remote = int(self.progress().get("rw_main_operation_remote_published", "0")) if op else 0
        if self.opt.push:
            actual = [git(self.root, "ls-remote", "--heads", "origin", "refs/heads/" + branch).split() for branch in ["rw-base", "rw-main"]]
            base_actual, target_actual = [row[0] if row else "" for row in actual]
            if (base_actual, target_actual) == (self.base_head, target):
                if self.opt.actions:
                    self.push(self.base_head, target)
                remote = 1
                print("Remote publication already completed; continuing local finalization.")
            else:
                need(not remote and (not op or (base_actual, target_actual) == (op["operation_remote_base_before"], op["operation_remote_target_before"])), "remote refs moved to values outside the operation publication transition")
                self.push(self.base_head, target)
                remote = 1
                interrupt("PASEO_TEST_INTERRUPT_AFTER_REMOTE_REFS_BEFORE_PROGRESS", "1", 96)
            if op:
                self.write_progress("publishing", len(self.overlays), self.base_head, 1, 0)
            interrupt("PASEO_TEST_INTERRUPT_AFTER_PUSH", "1", 92)
        for branch, before, after in [("rw-base", self.base_before, self.base_head), ("rw-main", self.target_before, target)]:
            need(tip(self.root, "refs/heads/" + branch) in [before, after], branch + " moved to a third value during local publication")
            if before:
                git(self.root, "branch", "-f", branch + "-backup-latest", before)
            git(self.root, "branch", "-f", branch, after)
        interrupt("PASEO_TEST_INTERRUPT_AFTER_LOCAL_REFS", "1", 94)
        git(self.root, "switch", "--quiet", "rw-main")
        if op:
            self.write_progress("awaiting-ready", len(self.overlays), self.base_head, remote, 1)
        self.retain_or_finish()
        print(f"Updated rw-base -> {self.base_head[:9]}\nUpdated rw-main -> {target[:9]}")
        print("Updated origin/rw-base and origin/rw-main atomically." if self.opt.push else "Remote unchanged; rerun with --push after review if needed.")
        self.result(1)

    def temporary_branch(self, prefix, ref):
        branch = f"{prefix}-{int(time.time() * 1000)}-{os.getpid()}"
        git(self.root, "switch", "--quiet", "--create", branch, ref)
        self.temporary.append(branch)
        return branch

    def legacy_candidate(self, base):
        if not self.opt.base_candidate:
            self.temporary_branch("rw-base-sync", base)
            if not contains(self.root, self.main, "HEAD"):
                git(self.root, "merge", "--ff-only", self.main) if contains(self.root, "HEAD", self.main) else git(self.root, "merge", "--no-ff", "--no-edit", "-m", f"Merge branch 'main' into {self.temporary[-1]}", self.main)
            base = tip(self.root, "HEAD")
        self.base_head = base
        self.temporary_branch("rw-main-rebuild", base)
        if self.opt.assembled:
            self.candidate = tip(self.root, self.opt.assembled + "^{commit}")
            need(self.candidate, "assembled candidate is not a commit")
            git(self.root, "reset", "--hard", self.candidate)
        else:
            for entry in self.overlays:
                git(self.root, "merge", "--no-ff", "--no-edit", "-m", f"Merge branch '{entry['name']}' into {self.temporary[-1]}", entry["head"])
            self.candidate = tip(self.root, "HEAD")

    def run(self):
        lock(self.root, self.opt.lock)
        if self.opt.status or self.opt.abort or self.opt.confirm:
            return self.control_operation()
        self.initialize()
        try:
            base = tip(self.root, self.opt.base_candidate + "^{commit}") if self.opt.base_candidate else self.base_before
            need(base, "base candidate is not a commit")
            self.candidate = ""
            if not self.opt.dry and not self.index.exists() and not self.opt.assembled:
                if contains(self.root, base, self.main):
                    base = self.main
                if contains(self.root, self.main, base) and self.target_matches(base):
                    self.base_head, self.candidate = base, self.target_before
            if self.opt.assembled:
                self.legacy_candidate(base)
            elif not self.candidate:
                if self.index.exists():
                    self.operation = load_operation(self.root, self.index.read_text().strip(), "main")
                else:
                    self.create_operation()
                self.assemble()
            need(self.base_head and contains(self.root, self.main, self.base_head), f"base candidate does not contain current main {self.main}")
            if self.opt.frozen:
                frozen_inputs(self.root, self.opt.frozen, [("base candidate", self.base_head)])
            for branch in ["rw-base-backup-latest", "rw-main-backup-latest"]:
                need(not worktree_for(self.control, branch), branch + " is checked out")
            target_worktree = worktree_for(self.control, "rw-main")
            need(not target_worktree or target_worktree.resolve() == self.root, f"rw-main is checked out in another worktree: {target_worktree}")
            for entry in self.overlays:
                clean_branch(self.control, entry["name"])
            unchanged = not self.opt.dry and self.base_before == self.base_head and self.target_matches(self.base_head)
            if not self.opt.actions:
                self.timed("readiness:toolchain", "mise", ["install"])
                activation = command(self.root, "mise", ["activate", "bash"]).stdout
                if activation.strip():
                    environment = command(self.root, "bash", ["-c", activation + "\nenv -0"]).stdout
                    os.environ.update(record.split("=", 1) for record in environment.split("\0") if "=" in record)
            if unchanged:
                print("No-op: rw-base and rw-main already match every input.")
                git(self.root, "switch", "--quiet", "rw-main")
            elif not self.temporary:
                self.temporary_branch("rw-main-rebuild", self.candidate)
            if not self.opt.actions:
                self.ensure_dependencies()
                self.timed("readiness:router-types", "node", [self.helpers["router"], "--root", self.root])
                if not unchanged:
                    self.readiness()
            self.verify_candidate()
            if self.opt.actions:
                self.request_refs = self.build_request(tip(self.root, "HEAD"))
            if unchanged:
                if self.opt.push:
                    self.push(self.base_head, self.target_before)
                if self.operation:
                    self.write_progress("awaiting-ready", len(self.overlays), self.base_head, int(self.progress().get("rw_main_operation_remote_published", "0")), 1)
                self.retain_or_finish()
                self.result(0)
                return
            print("Final candidate: " + tip(self.root, "HEAD"))
            if self.opt.dry:
                git(self.root, "switch", "--quiet", self.starting_branch)
                self.finish("completed")
                print("Dry run passed; product refs were not changed.")
            else:
                self.publish()
        finally:
            if self.temporary:
                if tip(self.root, "MERGE_HEAD"):
                    command(self.root, "git", ["merge", "--abort"], allow_failure=True)
                current = command(self.root, "git", ["symbolic-ref", "--quiet", "--short", "HEAD"], allow_failure=True).stdout.strip()
                if current in self.temporary:
                    command(self.root, "git", ["switch", "--quiet", self.starting_branch], allow_failure=True)
                for branch in reversed(self.temporary):
                    command(self.root, "git", ["branch", "-D", branch], allow_failure=True)
            if not self.opt.actions:
                self.bridge_directory.cleanup()


if __name__ == "__main__":
    def execute():
        opt = options(sys.argv[1:])
        return Rebuild(opt).run() if opt else 0
    sys.exit(main("rebuild-rw-main", execute))
