"""One locked, logged preflight bound to the original request and main snapshot."""
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from lifecycle import (
    ControlError, atomic_write, clean, clean_branch, command, contains, emit,
    control_script, frozen_inputs, git, interrupt, lock, lock_options, main, need, same_repository, stage,
    tip, worktree_for, write_state,
)


def options(argv):
    values = dict(root="", state="", run_id="", requested="", main_commit=None, push=False, actions=False, no_fetch=False, refresh=False, recording=False, accepting=False, sync=[])
    scalar = {"--build-root": "root", "--state-file": "state", "--run-id": "run_id", "--requested-at": "requested", "--main-commit": "main_commit"}
    flags = {"--push": "push", "--no-fetch": "no_fetch", "--refresh-main": "refresh", "--github-actions": "actions"}
    forwarding = {"--add-pr": 1, "--add-branch": 1, "--remove-branch": 1, "--accept-main-review": 1, "--accept-review-request": 1, "--accept-branch-head": 2, "--update-pr": 2, "--record-review-result": 4}
    index = 0
    while index < len(argv):
        flag = argv[index]
        if flag in ["--help", "-h"]:
            print("Usage: bash dwyanewang/prepare-rw-main-for-build.sh --build-root PATH --run-id ID [options]\n" + "\n".join([*scalar, *flags, *forwarding]))
            print("--main-commit SHA selects an upstream/main commit by unique ID (7-40 hex digits) "
                  "on initial sync or --refresh-main. Omit it for latest. Retry with --no-fetch alone.")
            return None
        if flag in flags:
            values[flags[flag]] = True
            index += 1
            continue
        count = 1 if flag in scalar else forwarding.get(flag)
        need(count and index + count < len(argv), "Unknown argument or missing value: " + flag, 2)
        if flag in scalar:
            need(not values[scalar[flag]], flag + " may only be specified once.", 2)
            if flag == "--main-commit":
                need(re.fullmatch(r"[0-9a-fA-F]{7,40}", argv[index + 1]), "--main-commit requires a 7-40 digit hexadecimal commit ID.", 2)
            values[scalar[flag]] = argv[index + 1]
        else:
            values["sync"].extend(argv[index:index + count + 1])
            values["accepting"] |= flag in ["--accept-main-review", "--accept-review-request"]
            values["recording"] |= flag == "--record-review-result"
            need(flag != "--record-review-result" or argv[index + 1], "Review request path must not be empty.", 2)
        index += count + 1
    opt = SimpleNamespace(**values)
    need(opt.root, "--build-root is required.", 2)
    if opt.actions:
        need(not opt.state, "--github-actions submits a remote build and cannot write a local --state-file", 2)
    need(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}", opt.run_id), "--run-id is required; retries must reuse the original ID with --no-fetch or --refresh-main.", 2)
    need(not opt.requested or re.fullmatch(r"[1-9][0-9]{0,9}", opt.requested), "invalid request time", 2)
    need(not (opt.no_fetch and opt.refresh), "--no-fetch and --refresh-main are mutually exclusive.", 2)
    need(not (opt.no_fetch and opt.main_commit), "--no-fetch reuses the frozen snapshot. Omit --main-commit on retries.", 2)
    need(not opt.accepting or opt.no_fetch, "Accepting review requires the same --run-id and --no-fetch; refresh separately before reviewing.", 2)
    need(not opt.recording or opt.no_fetch, "Recording review requires the same --run-id and --no-fetch; create the frozen review request first.", 2)
    return opt


class Tee:
    def __init__(self, stream, log):
        self.stream, self.log = stream, log
    def write(self, value):
        data = value if isinstance(value, bytes) else value.encode("utf8")
        self.stream.buffer.write(data)
        self.log.write(data)
        self.flush()
    def flush(self):
        self.stream.flush()
        self.log.flush()


class Preflight:
    def __init__(self, opt):
        self.opt, self.started = opt, int(time.time())
        self.root = Path(opt.root).resolve(strict=True)
        self.control = Path(git(Path(__file__).parent, "rev-parse", "--show-toplevel"))
        self.manifest = self.control / "dwyanewang/rw-main-branches.txt"
        need(self.manifest.is_file(), "missing manifest: " + str(self.manifest))
        need(Path(git(self.root, "rev-parse", "--show-toplevel")).resolve() == self.root, "--build-root must name the worktree root")
        need(self.root != self.control, "control and build worktrees must be distinct")
        same_repository(self.control, self.root)
        self.state = Path(opt.state).resolve() if opt.state else None
        need(not self.state or not self.state.is_dir(), "State file path is a directory", 2)

    def timed(self, label, args, cwd=None):
        stage(label + ":start")
        started = time.monotonic()
        # Windows selectors cannot watch subprocess pipes.
        def forward(pipe, output):
            while chunk := pipe.read1(65536):
                output.write(chunk)

        child = subprocess.Popen(list(map(str, args)), cwd=cwd or self.control,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, **lock_options())
        stderr = threading.Thread(target=forward, args=(child.stderr, sys.stderr))
        stderr.start()
        try:
            forward(child.stdout, sys.stdout)
        except BaseException:
            child.terminate()
            try:
                child.wait(timeout=4)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
            raise
        finally:
            stderr.join()
            child.stdout.close()
            child.stderr.close()
        status = child.wait()
        status = status if status >= 0 else 128 - status
        stage(f"{label}:end exit={status} elapsed={int(time.monotonic() - started)}s")
        if status:
            raise ControlError(label + " failed", status)

    def main_target(self):
        upstream = tip(self.control, "refs/remotes/upstream/main")
        need(upstream, "missing upstream/main after fetch")
        requested = self.opt.main_commit
        if not requested:
            return upstream
        matches = git(self.control, "rev-parse", "--disambiguate=" + requested.lower()).splitlines()
        need(matches, f"--main-commit {requested} was not found after fetch")
        need(len(matches) == 1, f"--main-commit {requested} is ambiguous. Use the full commit ID.")
        target = matches[0]
        need(git(self.control, "cat-file", "-t", target) == "commit", f"--main-commit {requested} is not a commit")
        need(contains(self.control, target, upstream), f"--main-commit {target} is outside upstream/main")
        stage(f"main:pin requested={requested} commit={target} upstream={upstream}")
        return target

    def synchronize(self):
        opt = self.opt
        snapshot, refreshes = self.run_dir / "main.snapshot", self.run_dir / "main.refreshes"
        need(not refreshes.is_symlink(), "main refresh log is a symlink")
        frozen, frozen_at, reason = "", "", "initial"
        if snapshot.is_file():
            contents = snapshot.read_bytes().decode()
            need("\n" in contents, "unreadable main snapshot: " + str(snapshot))
            first_line = contents.split("\n", 1)[0]
            fields = re.split(r"[ \t]+", first_line.strip(" \t"))
            need(len(fields) == 2 and re.fullmatch(r"[0-9a-f]{40}", fields[0]) and re.fullmatch(r"[1-9][0-9]{0,9}", fields[1]), "invalid main snapshot")
            frozen, frozen_at, reason = *fields, "refresh"
            need(opt.no_fetch or opt.refresh, "run already has a snapshot; use --no-fetch or --refresh-main")
        else:
            need(not opt.no_fetch, "--no-fetch requires an existing main snapshot")
        need(git(self.control, "symbolic-ref", "--quiet", "--short", "HEAD") == "chore/build-paseo", "control worktree must be on chore/build-paseo")
        clean(self.control)
        need(command(self.root, "git", ["symbolic-ref", "--quiet", "--short", "HEAD"], allow_failure=True).returncode == 0, "build worktree is detached")
        clean(self.root)
        for line in self.manifest.read_text().splitlines():
            branch = line.split("#", 1)[0].strip()
            if branch:
                clean_branch(self.control, branch)
        for remote in ["upstream", "origin"]:
            need(command(self.control, "git", ["remote", "get-url", remote], allow_failure=True).returncode == 0, "missing " + remote + " remote")
        main_worktree = worktree_for(self.control, "main")
        if main_worktree:
            clean(main_worktree)
        started, before = int(time.time()), tip(self.control, "refs/heads/main")
        need(before, "missing local branch: main")
        if opt.no_fetch:
            frozen_inputs(self.control, frozen)
            stage(f"main:reuse snapshot={frozen} frozen-at={frozen_at}")
        else:
            for remote in ["upstream", "origin"]:
                self.timed("main:fetch-" + remote, ["git", "fetch", remote, *(["--prune"] if remote == "origin" else [])])
            frozen = self.main_target()
            origin = tip(self.control, "refs/remotes/origin/main")
            need(tip(self.control, "refs/heads/main") == before, "main moved during fetch")
            for branch, current in [("main", before), ("origin/main", origin)]:
                need(not current or contains(self.control, current, frozen),
                     f"{branch} at {current} cannot fast-forward to {frozen}. Refusing to rewind or replace history.")
            if main_worktree:
                git(main_worktree, "merge", "--ff-only", frozen)
            else:
                git(self.control, "branch", "-f", "main", frozen)
            need(tip(self.control, "refs/heads/main") == frozen, "main moved during synchronization")
            frozen_at = str(int(time.time()))
            if origin != frozen:
                self.timed("main:push", ["git", "push", "origin", frozen + ":refs/heads/main"])
            atomic_write(snapshot, frozen + " " + frozen_at + "\n")
            with refreshes.open("a") as output:
                output.write(f"{frozen} {frozen_at} {reason}\n")
            stage(f"main:freeze snapshot={frozen} frozen-at={frozen_at} reason={reason}")
        emit(PASEO_MAIN_BEFORE=before, PASEO_MAIN_AFTER=frozen, PASEO_MAIN_SYNC_SECONDS=int(time.time()) - started)
        return before, frozen, frozen_at

    def execute(self, resume):
        before, frozen, frozen_at = self.synchronize()
        started = int(time.time())
        if not resume:
            try:
                self.timed("manifest:sync", [*control_script(self.control, "sync-rw-main-branches.py"), "--frozen-main", frozen, "--check-mergeability", *self.opt.sync])
            except ControlError as error:
                if error.status == 3:
                    emit(PASEO_PREFLIGHT_STATUS="review-required")
                raise
        emit(PASEO_MANIFEST_SYNC_SECONDS=int(time.time()) - started)
        if self.opt.recording:
            emit(PASEO_PREFLIGHT_STATUS="review-recorded")
            return
        if command(self.control, "git", ["diff", "--quiet", "--", self.manifest], allow_failure=True).returncode:
            emit(PASEO_PREFLIGHT_STATUS="manifest-changed")
            raise ControlError("Manifest changed; format, review, commit, and push it before rebuilding rw-main.", 4)
        starting = git(self.root, "branch", "--show-current")
        base_before, target_before = tip(self.root, "rw-base"), tip(self.root, "rw-main")
        started = int(time.time())
        rebuild = [*control_script(self.control, "rebuild_rw_main.py"), "--build-root", self.root, "--lock-fd", self.fd]
        args = [*rebuild, "--frozen-main", frozen, "--run-id", self.opt.run_id]
        if self.opt.actions:
            args += ["--github-actions"]
        elif self.opt.push:
            args += ["--push"]
        self.timed("integration" if self.opt.actions else "readiness", args)
        base_after, target_after = tip(self.root, "rw-base"), tip(self.root, "rw-main")
        rebuilt = target_before != target_after
        backup = tip(self.root, "refs/heads/rw-main-backup-latest")
        inputs = ["package.json", "package-lock.json", ":(glob)**/package.json", ":(glob)patches/**", "scripts/postinstall-patches.mjs"]
        dependencies = not self.opt.actions and (starting != "rw-main" or (rebuilt and (not backup or command(self.root, "git", ["diff", "--quiet", backup + "..rw-main", "--", *inputs], allow_failure=True).returncode != 0)))
        for actual, expected, name in [(tip(self.control, "main"), frozen, "main"), (tip(self.control, "rw-base"), base_after, "rw-base"), (tip(self.root, "HEAD"), target_after, "rw-main")]:
            need(actual == expected, name + " moved after readiness checks; rerun preflight")
        clean(self.control)
        clean(self.root)
        fields = dict(
            build_starting_branch=starting, rw_base_before=base_before, rw_base_after=base_after,
            rw_base_rebuilt=int(base_before != base_after), rw_main_before=target_before,
            rw_main_after=target_after, rw_main_rebuilt=int(rebuilt),
            dependencies_reinstalled=int(dependencies), control_head=tip(self.control, "HEAD"),
            main_before=before, main_after=frozen, paseo_build_run_id=self.opt.run_id,
            paseo_build_requested_at=self.requested, paseo_build_frozen_at=frozen_at,
            paseo_preflight_total_seconds=int(time.time()) - self.started, paseo_preflight_status="ready",
        )
        emit(**{"PASEO_" + key.upper(): value for key, value in fields.items() if key not in ["main_before", "main_after"] and not key.startswith("paseo_")})
        emit(PASEO_REBUILD_SECONDS=int(time.time()) - started, PASEO_PREFLIGHT_TOTAL_SECONDS=fields["paseo_preflight_total_seconds"])
        interrupt("PASEO_TEST_INTERRUPT_BEFORE_READY_STATE", "1", 95)
        if self.state:
            write_state(self.state, fields)
            emit(PASEO_PREFLIGHT_STATE_FILE=self.state)
        if self.operation_index.is_file():
            self.timed("readiness:confirm", [*rebuild, "--confirm-operation", self.operation_index.read_text().strip()])
        emit(PASEO_PREFLIGHT_STATUS="submitted" if self.opt.actions else "ready")

    def run(self):
        self.fd = lock(self.root)
        self.operation_index = self.root / ".dev/rw-main-operation"
        resume = self.operation_index.is_file()
        need(not resume or self.opt.no_fetch, "an rw-main operation is active; retry the original run with --no-fetch")
        need(not resume or not (self.opt.refresh or self.opt.sync), "an rw-main operation is active; abort it before refreshing main or changing the manifest request")
        if self.state:
            self.state.parent.mkdir(parents=True, exist_ok=True)
            self.state.unlink(missing_ok=True)
        self.run_dir = self.root / ".dev/build-paseo-runs" / self.opt.run_id
        need(not self.run_dir.is_symlink(), "run directory is a symlink")
        self.run_dir.mkdir(parents=True, exist_ok=True)
        attempt = time.strftime("%Y%m%d-%H%M%S") + "-" + str(os.getpid())
        os.environ.update(PASEO_BUILD_REQUEST_STAGE_LOG=str(self.run_dir / "preflight-stages.log"), PASEO_REVIEW_CACHE_DIR=str(self.run_dir / "review-cache"), PASEO_BUILD_ATTEMPT=attempt)
        stdout, stderr, status = sys.stdout, sys.stderr, 0
        with (self.run_dir / ("preflight-" + attempt + ".log")).open("ab") as output:
            sys.stdout, sys.stderr = Tee(stdout, output), Tee(stderr, output)
            try:
                stage("preflight:start")
                emit(PASEO_BUILD_RUN_ID=self.opt.run_id, PASEO_BUILD_RUN_DIR=self.run_dir)
                requested_file = self.run_dir / "requested-at"
                self.requested = requested_file.read_bytes().decode().rstrip("\n") if requested_file.is_file() else self.opt.requested or str(self.started)
                need(re.fullmatch(r"[1-9][0-9]{0,9}", self.requested), "invalid saved request time")
                need(not self.opt.requested or self.opt.requested == self.requested, "request time changed")
                need(int(self.requested) <= self.started, "request time is in the future")
                if not requested_file.is_file():
                    atomic_write(requested_file, self.requested + "\n")
                self.execute(resume)
            except (ControlError, OSError, ValueError, KeyError) as error:
                status = getattr(error, "status", 1)
                print("prepare-rw-main-for-build: " + str(error), file=sys.stderr)
            finally:
                stage(f"preflight:end exit={status} elapsed={int(time.time()) - self.started}s")
                sys.stdout, sys.stderr = stdout, stderr
        return status


if __name__ == "__main__":
    def execute():
        opt = options(sys.argv[1:])
        return Preflight(opt).run() if opt else 0
    sys.exit(main("prepare-rw-main-for-build", execute))
