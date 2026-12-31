"""Append-only lifecycle of tracked rw-base features and their frozen candidates."""
import os
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from lifecycle import (
    ControlError, clean, clean_branch, command, contains, control_script, emit, frozen_inputs, git,
    invoke, load_operation, lock, main, need, object_hash, read_state,
    remove_worktree, same_repository, stage, state_text, tip, worktree_for, write_state,
)
from rebuild_rw_main import reviewed_overlays
from rw_conflict_evidence import auto_stage_patch_unions, snapshot_conflict, validate_conflict


def options(argv):
    names = {"--build-root": "root", "--state-file": "state", "--run-id": "run_id", "--operation": "operation", "--replacement": "replacement", "--feature": "features", "--branch": "branches", "--adopt-commit": "adoptions"}
    values = dict(root="", state="", run_id="", operation="", replacement="", features=[], branches=[], adoptions=[], push=False, actions=False, action="")
    index = 0
    while index < len(argv):
        flag = argv[index]
        if flag in ["--help", "-h"]:
            print("Usage: bash dwyanewang/manage-rw-base.sh --build-root PATH [--push | --github-actions] [--state-file PATH] [--run-id ID] COMMAND [options]\nCommands: status, promote, maintain, retire, continue, abort\n" + "\n".join(names))
            return None
        if flag == "--github-actions":
            values["actions"] = True
            index += 1
            continue
        if flag == "--push":
            values["push"] = True
            index += 1
            continue
        if flag in ["status", "promote", "maintain", "retire", "continue", "abort"]:
            need(not values["action"], "Multiple commands specified.", 2)
            values["action"] = flag
            index += 1
            continue
        need(flag in names and index + 1 < len(argv), f"Unknown argument or missing value: {flag}", 2)
        name, value = names[flag], argv[index + 1]
        if isinstance(values[name], list):
            values[name].append(value)
        else:
            need(not values[name], flag + " may only be specified once.", 2)
            values[name] = value
        index += 2
    need(values["root"] and values["action"], "--build-root and a command are required.", 2)
    need(not values["run_id"] or re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}", values["run_id"]), "invalid run ID", 2)
    if values["actions"]:
        need(not values["state"] and (values["run_id"] or values["action"] == "continue"), "--github-actions requires a run-bound request without a local state file", 2)
    return SimpleNamespace(**values)


def feature_state(control):
    features, events, adopted, adopted_by, unmanaged = {}, {}, {}, {}, []
    if not tip(control, "refs/heads/rw-base"):
        return features, events, unmanaged
    keys = ["Paseo-Base-Feature", "Paseo-Base-Action", "Paseo-Source-Branch", "Paseo-Source-Head", "Paseo-Upstream-Replacement", "Paseo-Base-Adopted-Commit"]
    format_string = "%H%x00" + "".join(f"%(trailers:key={key},valueonly,separator=%x0A)%x00" for key in keys)
    tokens = git(control, "log", "-z", "--first-parent", "--reverse", "--extended-regexp", "--grep=^Paseo-Base-(Feature|Action):", "--format=" + format_string, "rw-base").split("\0")
    for index in range(0, len(tokens) - 1, 8):
        commit, feature, action, branch, head, replacement, adoptions, terminator = tokens[index:index + 8]
        need(not terminator, f"malformed rw-base history record for {commit}")
        if not feature and not action:
            continue
        need(re.fullmatch(r"[a-z0-9][a-z0-9-]*", feature), f"invalid Paseo-Base-Feature trailer on {commit}: {feature}")
        need(action in ["promote", "maintain", "retire"], f"invalid Paseo-Base-Action trailer on {commit}: {action}")
        state = features.setdefault(feature, dict(status="retired", branch="", head="", replacement="", integrations=[], adoptions=[]))
        events[commit] = feature
        for old in filter(None, adoptions.splitlines()):
            need(re.fullmatch(r"[0-9a-f]{40}", old), f"invalid Paseo-Base-Adopted-Commit trailer on {commit}: {old}")
            need(old not in adopted, f"rw-base commit {old} was adopted more than once")
            adopted[old], adopted_by[old] = feature, commit
            state["adoptions"].append(old)
        if action == "retire":
            need(state["status"] == "active", f"retirement {commit} targets inactive feature {feature}")
            need(replacement, f"retirement {commit} is missing Paseo-Upstream-Replacement")
            state.update(status="retired", replacement=replacement, integrations=[])
        else:
            need(state["status"] != "active" if action == "promote" else state["status"] == "active", f"{action} {commit} targets an invalid lifecycle state for {feature}")
            need(branch and re.fullmatch(r"[0-9a-f]{40}", head), f"{action} {commit} is missing valid source trailers")
            state.update(status="active", branch=branch, head=head, replacement="")
            state["integrations"] = [commit] if action == "promote" else [*state["integrations"], commit]
    main_commits = set(git(control, "rev-list", "--first-parent", "main").splitlines())
    tokens = git(control, "log", "-z", "--first-parent", "--format=%H%x00%s%x00%P%x00", "main..rw-base").split("\0")
    candidates = set()
    for index in range(0, len(tokens) - 1, 4):
        commit, subject, parents, terminator = tokens[index:index + 4]
        need(not terminator, f"malformed rw-base audit record for {commit}")
        parents = parents.split()
        if commit in events or (len(parents) == 2 and parents[1] in main_commits):
            continue
        candidates.add(commit)
        if commit not in adopted:
            unmanaged.append((commit, subject))
    for commit in adopted:
        need(commit in candidates, f"Paseo-Base-Adopted-Commit does not name an unmanaged first-parent commit: {commit}")
        need(contains(control, commit, adopted_by[commit] + "^1"), f"Paseo-Base-Adopted-Commit is not older than its lifecycle integration: {commit}")
    return features, events, unmanaged


class BaseLifecycle:
    def __init__(self, opt):
        self.opt, self.root, self.started = opt, Path(opt.root).resolve(strict=True), int(time.time())
        self.control = Path(git(Path(__file__).parent, "rev-parse", "--show-toplevel"))
        need(Path(git(self.root, "rev-parse", "--show-toplevel")).resolve() == self.root, "--build-root must name a Git worktree root")
        same_repository(self.control, self.root)
        need(git(self.control, "branch", "--show-current") == "chore/build-paseo", "control worktree must be on chore/build-paseo")
        self.state_file = str(Path(opt.state).resolve()) if opt.state else ""
        need(not self.state_file or not Path(self.state_file).is_dir(), "state file path is a directory")
        self.parent = self.root.parent / ".paseo-rw-base-operations"

    def status(self):
        need(not self.opt.features and not self.opt.branches and not self.opt.adoptions, "status does not accept feature, branch, or adoption options")
        need(not self.state_file and not self.opt.run_id, "status does not accept --state-file or --run-id")
        features, _, unmanaged = feature_state(self.control)
        if not features:
            print("No tracked rw-base features.")
        for feature, state in features.items():
            line = f"{feature}\t{state['status']}\tsource={state['branch'] or '-'}@{state['head'] or '-'}\tintegrations={len(state['integrations'])}"
            if state["adoptions"]:
                line += f"\tadoptions={len(state['adoptions'])}"
            if state["status"] == "retired":
                line += "\treplacement=" + state["replacement"]
            print(line)
        if unmanaged:
            print("Unmanaged rw-base first-parent commits:")
            for commit, subject in unmanaged:
                print(f"UNMANAGED\t{commit}\t{subject}")

    def run_snapshot(self, run_id):
        directory = self.root / ".dev/build-paseo-runs" / run_id
        need(directory.is_dir() and not directory.is_symlink(), "build request directory is missing or a symlink")
        for name in ["requested-at", "main.snapshot"]:
            need((directory / name).is_file() and not (directory / name).is_symlink(), "build request " + name + " is missing or a symlink")
        requested = (directory / "requested-at").read_bytes().decode().rstrip("\n")
        snapshot = (directory / "main.snapshot").read_bytes().decode().rstrip("\n")
        match = re.fullmatch(r"([0-9a-f]{40}) ([1-9][0-9]{0,9})", snapshot)
        need(re.fullmatch(r"[1-9][0-9]{0,9}", requested) and match, "invalid build request main snapshot")
        need(int(requested) <= int(match[2]) <= self.started, "invalid build request time ordering")
        os.environ["PASEO_BUILD_REQUEST_STAGE_LOG"] = str(directory / "preflight-stages.log")
        return match[1], requested, match[2]

    def refresh(self):
        for remote in ["upstream", "origin"]:
            need(command(self.control, "git", ["remote", "get-url", remote], allow_failure=True).returncode == 0, "missing " + remote + " remote")
        git(self.control, "fetch", "upstream")
        git(self.control, "fetch", "origin", "--prune")

    def synchronize_main(self):
        main_worktree = worktree_for(self.control, "main")
        if main_worktree:
            clean(main_worktree)
        before = tip(self.control, "main")
        self.refresh()
        if main_worktree:
            git(main_worktree, "merge", "--ff-only", "upstream/main")
        else:
            need(contains(self.control, "main", "upstream/main"), "main cannot be fast-forwarded to upstream/main")
            git(self.control, "branch", "-f", "main", "upstream/main")
        after = tip(self.control, "main")
        if tip(self.control, "refs/remotes/origin/main") == after:
            print("origin/main already matches; remote unchanged.")
        else:
            git(self.control, "push", "origin", "main:main")
            print("Updated origin/main.")
        emit(PASEO_MAIN_BEFORE=before, PASEO_MAIN_AFTER=after)
        return after

    def prepare_state(self):
        if self.state_file:
            file = Path(self.state_file)
            file.parent.mkdir(parents=True, exist_ok=True)
            file.unlink(missing_ok=True)

    def progress(self, phase, index):
        write_state(self.operation["directory"] / "progress.env", dict(operation_phase=phase, operation_index=index))

    def load(self, request):
        self.operation = load_operation(self.root, request, "base")
        op = self.operation
        need(op.get("operation_version") == "1", "unsupported operation request version")
        for field, default in [("mode", "standalone"), ("run_id", ""), ("requested_at", ""), ("frozen_at", ""), ("state_file", ""), ("adopted_commits", [])]:
            op.setdefault("operation_" + field, default)
        need(op["operation_mode"] in ["standalone", "run-bound"], "invalid operation mode")
        if op["operation_mode"] == "run-bound":
            need(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}", op["operation_run_id"]) and all(re.fullmatch(r"[1-9][0-9]{0,9}", op[field]) for field in ["operation_requested_at", "operation_frozen_at"]), "invalid run-bound operation coordinates")
        else:
            need(not any(op[field] for field in ["operation_run_id", "operation_requested_at", "operation_frozen_at"]), "standalone operation contains build request coordinates")

    def verify(self):
        op = self.operation
        need(tip(self.control, "HEAD") == op["operation_control"], "control HEAD moved since the operation was created")
        need(tip(self.control, "main") == op["operation_main"], "main moved since the operation was created")
        if op["operation_mode"] == "run-bound":
            frozen_inputs(self.control, op["operation_main"])
            saved_main, requested, frozen = self.run_snapshot(op["operation_run_id"])
            need(requested == op["operation_requested_at"], "build request time changed since the operation was created")
            need((saved_main, frozen) == (op["operation_main"], op["operation_frozen_at"]), "build request main snapshot changed since the operation was created")
        else:
            for remote in ["upstream", "origin"]:
                need(tip(self.control, f"refs/remotes/{remote}/main") == op["operation_main"], remote + "/main moved since the operation was created")
        phase = read_state(op["directory"] / "progress.env").get("operation_phase")
        current, expected = tip(self.control, "rw-base"), tip(op["operation_worktree"], "HEAD")
        need(current == op["operation_base_before"] or (phase == "ready" and current == expected), "rw-base moved since the operation was created")
        for branch, head in zip(op["operation_branches"], op["operation_heads"]):
            need(tip(self.control, branch) == head, "source branch " + branch + " moved since the operation was created")
            need(tip(self.control, "refs/remotes/origin/" + branch) == head, "origin/" + branch + " moved since the operation was created")

    def cleanup(self):
        op = self.operation
        remove_worktree(self.control, op)
        for pattern in ["merge-message-*", "progress.env", "conflict.env", "conflict-patch-targets.env", "conflict-ls-files-u.txt"]:
            for file in op["directory"].glob(pattern):
                file.unlink()
        Path(op["request"] + ".meta").unlink(missing_ok=True)
        Path(op["request"]).unlink(missing_ok=True)
        if not list(op["directory"].iterdir()):
            op["directory"].rmdir()

    def create(self, fields):
        token = object_hash(self.control, state_text(fields))
        directory = self.parent / token
        need(not directory.exists(), "operation token already exists: " + token)
        directory.mkdir()
        request = directory / (token + ".env")
        write_state(request, fields, 0o400)
        write_state(str(request) + ".meta", dict(operation_branch_name="rw-base-operation-" + token, operation_worktree=str(directory / "worktree")), 0o400)
        self.load(request)

    def pause(self, phase, index, source):
        snapshot_conflict(self.operation, phase, index, source, self.control, "base")
        auto_stage_patch_unions(self.operation)
        emit(PASEO_RW_BASE_OPERATION=self.operation["request"])
        print(f"Resolve the {phase} conflict in {self.operation['operation_worktree']}, then run continue.")
        raise ControlError("rw-base integration conflict", 5)

    def message(self, index):
        op = self.operation
        feature, action = op["operation_features"][index], op["operation_action"]
        lines = [f"chore(rw-base): {action} {feature}", "", "Paseo-Base-Feature: " + feature, "Paseo-Base-Action: " + action, "Paseo-Source-Branch: " + op["operation_branches"][index], "Paseo-Source-Head: " + op["operation_heads"][index], "Paseo-Main-Head: " + op["operation_main"]]
        if action == "maintain":
            lines.extend("Paseo-Base-Adopted-Commit: " + commit for commit in op["operation_adopted_commits"])
        return "\n".join(lines) + "\n"

    def integrate(self, start):
        op, root = self.operation, self.operation["operation_worktree"]
        replay = op["operation_action"] == "retire"
        sources = op["operation_replay_commits"] if replay else op["operation_heads"]
        for index in range(start, len(sources)):
            self.progress("replay" if replay else "feature", index)
            before = tip(root, "HEAD")
            args = ["cherry-pick", "--keep-redundant-commits", "-m", "1", sources[index]] if replay else ["merge", "--no-verify", "--no-ff", "--no-edit", "-m", self.message(index), sources[index]]
            status = invoke(root, "git", ["-c", "core.hooksPath=/dev/null", "-c", "rerere.enabled=false", "-c", "rerere.autoupdate=false", *args], dict(GIT_MERGE_AUTOEDIT="no"))
            if status:
                self.pause("replay" if replay else "feature", index, sources[index])
            need(replay or tip(root, "HEAD") != before, op["operation_branches"][index] + " adds no new change to rw-base" if not replay else "")
        if replay:
            parents = ["-p", op["operation_base_before"]]
            if not contains(self.control, op["operation_main"], op["operation_base_before"]):
                parents += ["-p", op["operation_main"]]
            message = f"chore(rw-base): retire {op['operation_features'][0]}\n\nPaseo-Base-Feature: {op['operation_features'][0]}\nPaseo-Base-Action: retire\nPaseo-Main-Head: {op['operation_main']}\nPaseo-Upstream-Replacement: {op['operation_replacement']}\n"
            commit = command(root, "git", ["commit-tree", tip(root, "HEAD^{tree}"), *parents], input=message).stdout.strip()
            git(root, "reset", "--hard", commit)
        self.progress("ready", len(sources))

    def finalize(self):
        op = self.operation
        starting_branch, target_before = git(self.root, "branch", "--show-current"), tip(self.control, "rw-main")
        program, *rebuild = control_script(self.control, "rebuild_rw_main.py")
        rebuild += ["--build-root", self.root, "--lock-fd", self.fd]
        args = [*rebuild, "--base-candidate", op["operation_branch_name"], "--parent-operation", op["request"]]
        if op["operation_mode"] == "run-bound":
            args += ["--frozen-main", op["operation_main"]]
        if op.get("operation_github_actions") == "1":
            args += ["--github-actions", "--run-id", op["operation_run_id"]]
        elif self.opt.push:
            args += ["--push"]
        status = invoke(self.control, program, args)
        if status:
            emit(PASEO_RW_BASE_OPERATION=op["request"])
            print("rw-main integration paused; continue this lifecycle operation after resolving the child operation." if status == 6 else f"rw-main rebuild or publication failed (exit {status}); the operation was retained. Inspect the preceding error.\nFor network or environment failures, fix the environment and retry continue --operation with the same lifecycle request. Publication may have started; do not abort or change source refs based only on this exit status.")
            raise ControlError("rw-main rebuild or publication failed", status)
        child_index = self.root / ".dev/rw-main-operation"
        child_request = child_index.read_text().strip() if child_index.exists() else ""
        if child_request:
            target_before = read_state(child_request)["operation_target_before"]
        base_after, target_after = tip(self.control, "rw-base"), tip(self.control, "rw-main")
        dependencies = starting_branch != "rw-main" or not target_before or command(self.root, "git", ["diff", "--quiet", f"{target_before}..{target_after}", "--", "package.json", "package-lock.json", ":(glob)**/package.json", ":(glob)patches/**", "scripts/postinstall-patches.mjs"], allow_failure=True).returncode != 0
        if self.state_file:
            fields = dict(
                build_starting_branch=starting_branch,
                rw_base_before=op["operation_base_before"], rw_base_after=base_after,
                rw_base_rebuilt=int(op["operation_base_before"] != base_after),
                rw_main_before=target_before, rw_main_after=target_after,
                rw_main_rebuilt=int(target_before != target_after),
                dependencies_reinstalled=int(dependencies),
                control_head=tip(self.control, "HEAD"),
                main_before=op["operation_main"], main_after=tip(self.control, "main"),
                paseo_build_run_id=op["operation_run_id"],
                paseo_build_requested_at=op["operation_requested_at"],
                paseo_build_frozen_at=op["operation_frozen_at"],
                paseo_preflight_total_seconds=int(time.time()) - self.started,
                paseo_preflight_status="ready",
            )
            try:
                write_state(self.state_file, fields)
            except (ControlError, OSError):
                Path(self.state_file).unlink(missing_ok=True)
                emit(PASEO_RW_BASE_OPERATION=op["request"])
                if child_request:
                    emit(PASEO_RW_MAIN_OPERATION=child_request)
                raise ControlError("could not write ready state; lifecycle and rw-main operations were retained for retry") from None
            emit(PASEO_PREFLIGHT_STATE_FILE=self.state_file)
        if child_request:
            need(invoke(self.control, program, [*rebuild, "--confirm-operation", child_request]) == 0, "could not confirm rw-main ready state")
        self.cleanup()
        stage(f"lifecycle:complete action={op['operation_action']} main={op['operation_main']}")
        print("rw-base lifecycle operation completed.")

    def continue_operation(self):
        need(not self.opt.adoptions and not self.opt.run_id, "continue does not accept --adopt-commit or --run-id")
        need(self.opt.operation, "continue requires --operation REQUEST")
        self.load(self.opt.operation)
        op = self.operation
        need(not self.opt.actions or op.get("operation_github_actions") == "1", "operation build mode changed")
        need(not self.state_file or self.state_file == op["operation_state_file"], "--state-file does not match the frozen operation request")
        self.state_file = op["operation_state_file"]
        if op["operation_mode"] == "standalone":
            self.refresh()
        else:
            os.environ["PASEO_BUILD_REQUEST_STAGE_LOG"] = str(self.root / ".dev/build-paseo-runs" / op["operation_run_id"] / "preflight-stages.log")
        stage(f"lifecycle:continue:start action={op['operation_action']} main={op['operation_main']}")
        self.prepare_state()
        self.verify()
        state = read_state(op["directory"] / "progress.env")
        need(state, "operation progress is missing")
        phase, index = state["operation_phase"], int(state["operation_index"])
        if phase in ["sync", "feature", "replay"]:
            need(not git(op["operation_worktree"], "diff", "--name-only", "--diff-filter=U"), "the " + phase + " merge still has unresolved files")
            snapshot = read_state(op["directory"] / "conflict.env")
            if snapshot:
                need(snapshot["conflict_phase"] == phase, "conflict snapshot phase does not match operation progress")
                validate_conflict(op, "base")
            git(op["operation_worktree"], "-c", "core.hooksPath=/dev/null", *( ["cherry-pick", "--continue"] if phase == "replay" else ["commit", "--no-verify", "--no-edit"]))
            self.integrate(0 if phase == "sync" else index + 1)
        else:
            need(phase == "ready", "invalid operation phase: " + phase)
        self.finalize()

    def start_operation(self):
        opt = self.opt
        need(not opt.operation, opt.action + " does not accept --operation")
        clean(self.control)
        clean(self.root)
        clean_branch(self.control, "rw-main")
        self.prepare_state()
        if opt.run_id:
            main_head, requested, frozen = self.run_snapshot(opt.run_id)
            frozen_inputs(self.control, main_head)
            stage(f"lifecycle:main-reuse snapshot={main_head} frozen-at={frozen}")
        else:
            main_head, requested, frozen = self.synchronize_main(), "", ""
        reviewed_overlays(self.control, main_head)
        mode = "run-bound" if opt.run_id else "standalone"
        stage(f"lifecycle:{opt.action}:start mode={mode} main={main_head}")
        base = tip(self.control, "rw-base")
        features, events, unmanaged = feature_state(self.control)
        need(not opt.adoptions or opt.action == "maintain", "--adopt-commit is only accepted by maintain")
        need(not opt.adoptions or len(opt.features) == 1, "--adopt-commit requires a single --feature")
        adopted = []
        for ref in opt.adoptions:
            commit = tip(self.control, ref + "^{commit}")
            need(commit, "cannot resolve --adopt-commit: " + ref)
            need(commit in dict(unmanaged), "--adopt-commit is not currently UNMANAGED on rw-base: " + commit)
            need(commit not in adopted, "duplicate --adopt-commit: " + commit)
            adopted.append(commit)
        unmanaged = [(commit, subject) for commit, subject in unmanaged if commit not in adopted]
        need(not unmanaged, "unmanaged rw-base first-parent commits prevent lifecycle inference: " + "; ".join(commit + " " + subject for commit, subject in unmanaged) + "; inspect and explicitly reconcile these commits before promote/maintain/retire; reviewed historical commits may be passed to maintain with --adopt-commit")
        heads, replays = [], []
        if opt.action in ["promote", "maintain"]:
            need(opt.features, opt.action + " requires --feature")
            need(len(opt.features) == len(opt.branches), "each --feature must have one matching --branch")
            need(not opt.replacement, opt.action + " does not accept --replacement")
            seen = set()
            for feature, branch in zip(opt.features, opt.branches):
                need(re.fullmatch(r"[a-z0-9][a-z0-9-]*", feature), "invalid feature ID: " + feature)
                need(feature not in seen, "duplicate requested feature: " + feature)
                seen.add(feature)
                active = features.get(feature, {}).get("status") == "active"
                need(not active if opt.action == "promote" else active, "feature is already active: " + feature if opt.action == "promote" else "feature is not active: " + feature)
                need(command(self.control, "git", ["check-ref-format", "--branch", branch], allow_failure=True).returncode == 0, "invalid source branch: " + branch)
                head, remote = tip(self.control, "refs/heads/" + branch), tip(self.control, "refs/remotes/origin/" + branch)
                need(head, "missing local source branch: " + branch)
                need(remote, "missing origin source branch: " + branch)
                need(head == remote, f"{branch} differs from origin/{branch}; synchronize it first")
                clean_branch(self.control, branch)
                heads.append(head)
            need(base or opt.action == "promote", "cannot maintain a feature before rw-base exists")
        else:
            need(len(opt.features) == 1 and not opt.branches, "retire requires exactly one --feature and no --branch")
            need(opt.replacement, "retire requires --replacement")
            feature = opt.features[0]
            need(features.get(feature, {}).get("status") == "active", "feature is not active: " + feature)
            need(base, "rw-base does not exist")
            selected = {commit for name, state in features.items() if name != feature and state["status"] == "active" for commit in state["integrations"]}
            replays = [commit for commit in events if commit in selected]
        fields = dict(
            operation_version=1, operation_action=opt.action,
            operation_github_actions=int(opt.actions),
            operation_base_before=base, operation_main=main_head,
            operation_control=tip(self.control, "HEAD"),
            operation_state_file=self.state_file, operation_mode=mode,
            operation_run_id=opt.run_id, operation_requested_at=requested,
            operation_frozen_at=frozen, operation_replacement=opt.replacement,
            operation_feature_count=len(opt.features), operation_replay_count=len(replays),
            operation_features=opt.features, operation_branches=opt.branches,
            operation_heads=heads, operation_replay_commits=replays,
            operation_adopted_commits=adopted,
        )
        self.create(fields)
        op = self.operation
        git(self.control, "worktree", "add", "--quiet", "-b", op["operation_branch_name"], op["operation_worktree"], main_head if opt.action == "retire" else base or main_head)
        if opt.action != "retire" and not contains(self.control, main_head, op["operation_branch_name"]):
            self.progress("sync", 0)
            if invoke(op["operation_worktree"], "git", ["-c", "core.hooksPath=/dev/null", "-c", "rerere.enabled=false", "-c", "rerere.autoupdate=false", "merge", "--no-verify", "--no-ff", "--no-edit", main_head], dict(GIT_MERGE_AUTOEDIT="no")):
                self.pause("sync", 0, main_head)
        self.integrate(0)
        self.finalize()

    def run(self):
        if self.opt.action == "status":
            return self.status()
        self.fd = lock(self.root)
        self.parent.mkdir(exist_ok=True)
        configured = command(self.control, "git", ["config", "--local", "--get", "rerere.enabled"], allow_failure=True).stdout.strip()
        if not configured:
            git(self.control, "config", "--local", "rerere.enabled", "false")
        if self.opt.action == "abort":
            need(not self.state_file and not self.opt.run_id and not self.opt.adoptions, "abort does not accept --state-file, --run-id, or --adopt-commit")
            need(self.opt.operation, "abort requires --operation REQUEST")
            self.load(self.opt.operation)
            child = self.root / ".dev/rw-main-operation"
            if child.exists():
                request = child.read_text().strip()
                need(not Path(request).is_file() or read_state(request).get("operation_parent_request") != self.operation["request"], "rw-main child operation is still active: " + request + "; abort the child first")
            self.cleanup()
            print("Aborted rw-base operation.")
        elif self.opt.action == "continue":
            self.continue_operation()
        else:
            self.start_operation()


if __name__ == "__main__":
    def execute():
        opt = options(sys.argv[1:])
        return BaseLifecycle(opt).run() if opt else 0
    sys.exit(main("manage-rw-base", execute))
