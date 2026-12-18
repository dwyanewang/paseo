"""Preflight contracts against separate real control, build, and source worktrees."""
import os
import re
import sys
from pathlib import Path
from build_fixture import (add_remotes, clone_repo, commit, copy_controls, executable,
                           git, has, held_lock, lacks, mise_fixture, npm_fixture, ok,
                           read, run, sandbox, seed, write)


class Fixture:
    def __init__(self, parent, case):
        self.parent, self.control, self.build = parent, parent / "control", parent / "build"
        self.feature, self.bin = parent / "feature-one", parent / "bin"
        self.state, self.log, self.mise_log = parent / "preflight.env", parent / "commands.log", parent / "mise-calls.log"
        self.bin.mkdir()
        advance, rebuild = 7 <= case <= 14 or case >= 16, case in [1, 3, 4, 5, 6, 15]
        seed(self.control, workspaces=["highlight", "relay", "protocol", "client", "server", "cli"], files={"seed.txt": "seed\n"}, message="seed")
        self.reviewed = self.g("rev-parse", "main")
        if advance:
            self.g("switch", "-c", "feature/one")
            write(self.control, "feature.txt", "feature\n")
            commit(self.control, "feature", "feature.txt")
            head = self.g("rev-parse", "HEAD")
            self.g("switch", "main")
        self.upstream, self.origin = parent / "upstream.git", parent / "origin.git"
        add_remotes(self.control, {"upstream": self.upstream, "origin": self.origin})
        self.g("branch", "rw-base", "main")
        self.g("branch", "rw-main", "rw-base")
        if rebuild:
            write(self.control, "main-change.txt", "main change\n")
            commit(self.control, "advance main", "main-change.txt")
            for remote in ["upstream", "origin"]:
                self.g("push", remote, "main:main")
        self.g("push", "origin", "rw-base:rw-base", "rw-main:rw-main")
        self.g("worktree", "add", self.build, "rw-main")
        if advance:
            self.g("worktree", "add", self.feature, "feature/one")
        self.g("switch", "-c", "chore/build-paseo")
        self.tools = self.control / "dwyanewang"
        copy_controls(self.tools)
        manifest = f"feature/one # Personal branch # reviewed-main:{self.reviewed} # reviewed-head:{head}\n" if advance else "# Empty test manifest\n"
        self.manifest = write(self.tools, "rw-main-branches.txt", manifest)
        commit(self.control, "add controls", "dwyanewang")
        executable(self.bin / "gh", "#!/usr/bin/env bash\nexit 0\n")
        mise_fixture(self.bin / "mise", log_env="PASEO_TEST_MISE_CALL_LOG", install_output="mise tools ready")
        npm_fixture(self.bin / "npm", "prepare")
        self.env = dict(PASEO_TEST_BUILD_ROOT=str(self.build), PASEO_TEST_COMMAND_LOG=str(self.log),
                        PASEO_TEST_MISE_CALL_LOG=str(self.mise_log), PATH=str(self.bin) + ":" + os.environ["PATH"])
        self.upstream_main = self.reviewed
        if advance:
            self.updater = clone_repo(self.upstream, parent / "upstream-updater")
            self.upstream_main = self.advance("upstream.txt", "upstream\n")
        self.index = self.build / ".dev/rw-main-operation"
        self.stamp = self.build / ".dev/build-paseo-server-build.env"
        self.runs = self.build / ".dev/build-paseo-runs"

    def g(self, *args):
        return git(self.control, *args)

    def prepare(self, *args, status=0):
        return ok(run(self.control, "bash", self.tools / "prepare-rw-main-for-build.sh", "--build-root", self.build, "--push", "--state-file", self.state, *args, env=self.env), status)

    def advance(self, file, value):
        write(self.updater, file, value)
        commit(self.updater, "upstream change", file)
        git(self.updater, "push", "origin", "main")
        return git(self.updater, "rev-parse", "HEAD")

    def ready(self, **fields):
        has(self.state.read_text(), "^paseo_preflight_status=ready$", *(f"^{key}={value}$" for key, value in fields.items()))

    def unlocked(self):
        ok(run(self.control, "/usr/bin/flock", "-n", self.build / ".dev/build-paseo-artifacts.lock", "true"))

    def remote(self, branch):
        return self.g("ls-remote", "--heads", "origin", branch).split()[0]


def request(result):
    match = re.search(r"^PASEO_REVIEW_REQUEST_FILE=(.+)$", result.stdout, re.M)
    assert match, result.stdout
    return Path(match[1])


def no_op(f, _case):
    result = f.prepare("--run-id", "no-op")
    has(result.stdout, "No-op: rw-base and rw-main already match every input", "PASEO_RW_BASE_REBUILT=0", "PASEO_RW_MAIN_REBUILT=0", "PASEO_DEPENDENCIES_REINSTALLED=0", "PASEO_PREFLIGHT_STATUS=ready")
    f.ready(rw_base_after=f.reviewed, main_after=f.upstream_main, control_head=f.g("rev-parse", "HEAD"))
    assert f.state.stat().st_mode & 0o777 == 0o600
    assert not list(f.parent.glob("preflight.env.tmp.*"))
    assert git(f.build, "branch", "--show-current") == "rw-main"
    assert f.mise_log.read_text().splitlines() == ["install", "activate bash"]
    f.unlocked()


def stamp(f, _case):
    has(f.prepare("--run-id", "stamp").stdout, "PASEO_SERVER_BUILD_STAMP_FILE=")
    has(f.log.read_text(), r"npm\|run build:server")
    fields = dict(line.split("=", 1) for line in f.stamp.read_text().splitlines())
    assert fields["paseo_build_stamp_version"] == "1" and fields["paseo_build_stamp_validation_level"] == "readiness"
    assert fields["paseo_build_stamp_head"] == git(f.build, "rev-parse", "HEAD")
    assert re.fullmatch("[0-9a-f]{40}", fields["paseo_build_stamp_tree"])
    assert re.fullmatch(r"v?[0-9][0-9A-Za-z.+_-]*", fields["paseo_build_stamp_node_version"])
    assert fields["paseo_build_stamp_npm_version"] == "10.9.0"
    for kind in ["toolchain", "dependencies", "outputs"]:
        assert re.fullmatch("[0-9a-f]{64}", fields[f"paseo_build_stamp_{kind}_sha256"])
    assert f.stamp.stat().st_mode & 0o777 == 0o600
    git(f.build, "commit", "--allow-empty", "-m", "same tree")
    script = 'source "$1"; paseo_verify_build_stamp "$2" "$3" "$4" readiness HEAD'
    for identity, status in [("tree", 0), ("exact-head", 1)]:
        ok(run(f.control, "bash", "-c", script, "verify-stamp", f.tools / "build-paseo-state.sh", f.build, f.stamp, identity, env=f.env), status)


def locked(f, _case):
    f.state.write_text("previous-state\n")
    with held_lock(f.build / ".dev/build-paseo-artifacts.lock"):
        has(f.prepare("--run-id", "locked", status=1).stderr, "another build-paseo workflow already owns the build root")
        assert f.state.read_text() == "previous-state\n"


def recovery(f, case):
    point, status = {3: ("AFTER_PUSH", 92), 4: ("AFTER_REMOTE_REFS_BEFORE_PROGRESS", 96), 5: ("AFTER_LOCAL_REFS", 94), 6: ("BEFORE_READY_STATE", 95)}[case]
    key, run_id = "PASEO_TEST_INTERRUPT_" + point, "publication-recovery"
    f.env[key] = "1"
    f.prepare("--run-id", run_id, status=status)
    remote = f.remote("rw-main")
    assert f.index.is_file() and not f.state.exists()
    operation = Path(f.index.read_text().strip())
    assert (operation.parent / "worktree").is_dir()
    if case in [3, 4]:
        assert remote != f.g("rev-parse", "rw-main")
    if case == 4:
        base = f.remote("rw-base")
        for partial in [False, True]:
            if partial:
                f.g("update-ref", "refs/heads/rw-base", base)
            result = ok(run(f.control, "bash", f.tools / "rebuild-rw-main.sh", "--build-root", f.build, "--abort-operation", operation, env=f.env), 1)
            has(result.stderr, "publication may have started; resume finalization")
            assert f.index.read_text().strip() == str(operation) and not (operation.parent / "result").exists()
        assert f.g("rev-parse", "rw-base") == base and f.g("rev-parse", "rw-main") != remote
    if case == 5:
        assert git(f.build, "rev-parse", "HEAD") == f.g("rev-parse", "rw-main")
    del f.env[key]
    f.log.write_text("")
    f.prepare("--run-id", run_id, "--no-fetch")
    assert f.g("rev-parse", "rw-main") == remote and not f.index.exists()
    f.ready()
    if case in [3, 5]:
        lacks(f.log.read_text(), "run build:server")
    if case == 4:
        assert f.g("rev-parse", "rw-base") == base
    if case == 6:
        assert read(operation.parent, "result").startswith("completed ")


def invalid_request(f, case):
    f.state.write_text("previous-state\n")
    if case == 7:
        has(f.prepare(status=2).stderr, "--run-id is required")
    else:
        has(f.prepare("--run-id", "record-without-freeze", "--record-review-result", "request.tsv", "feature/one", "keep", "evidence.txt", status=2).stderr, "Recording review requires.*--no-fetch")
        has(f.prepare("--run-id", "empty-review", "--no-fetch", "--record-review-result", "", "feature/one", "keep", "evidence.txt", status=2).stderr, "Review request path must not be empty")
    assert f.g("rev-parse", "main") == f.reviewed and f.state.read_text() == "previous-state\n"
    assert not f.runs.exists()


def record_review(f, _case):
    args = ["--run-id", "record-review"]
    pending = request(f.prepare(*args, status=3))
    evidence = write(f.parent, "review.txt", "Feature one remains necessary; upstream only adds upstream.txt.\n")
    manifest, refs = f.manifest.read_text(), f.g("show-ref")
    record = [*args, "--no-fetch", "--record-review-result", pending, "feature/one", "keep", evidence]
    result = f.prepare(*record)
    has(result.stdout, "PASEO_PREFLIGHT_STATUS=review-recorded")
    lacks(result.stdout, "readiness:start|PASEO_REBUILD_SECONDS=")
    assert f.manifest.read_text() == manifest and f.g("show-ref") == refs
    assert not any(file.exists() for file in [f.log, f.mise_log, f.state, f.index])
    cached = list((f.runs / "record-review/review-cache").glob("*.evidence"))
    assert len(cached) == 1 and cached[0].read_text() == evidence.read_text()
    evidence.write_text("")
    lacks(f.prepare(*record, status=1).stdout, "PASEO_PREFLIGHT_STATUS=review-recorded")
    assert not f.state.exists()
    has(f.prepare(*args, "--no-fetch", "--accept-review-request", pending, status=4).stdout, r"manifest:review-reuse branch=feature/one")
    assert not f.state.exists()


def semantic_review(f, _case):
    first = f.prepare("--run-id", "review-status", status=3)
    has(first.stdout, "Semantic review required before rebuilding rw-main", "Mergeability preflight: PASS", f.upstream_main, r"upstream\.txt", "PASEO_PREFLIGHT_STATUS=review-required")
    lacks(first.stdout, "PASEO_REBUILD_SECONDS=")
    pending = request(first)
    assert pending.is_file() and not f.state.exists() and f.g("rev-parse", "main") == f.upstream_main
    accepted = f.prepare("--run-id", "review-status", "--no-fetch", "--accept-review-request", pending, status=4)
    has(accepted.stdout, "PASEO_PREFLIGHT_STATUS=manifest-changed")
    lacks(accepted.stdout, "PASEO_REBUILD_SECONDS=")
    assert not f.state.exists()


def frozen_request(f, _case):
    args = ["--run-id", "frozen-review", "--requested-at", "1700000000"]
    pending = request(f.prepare(*args, status=3))
    newer = f.advance("later.txt", "later upstream\n")
    git(f.feature, "fetch", "upstream")
    runs = sorted(f.runs.iterdir())
    has(f.prepare(status=2).stderr, "--run-id is required")
    assert sorted(f.runs.iterdir()) == runs and f.g("rev-parse", "main") == f.upstream_main
    has(f.prepare(*args, status=1).stderr, "--no-fetch.*--refresh-main")
    assert f.g("rev-parse", "main") == f.upstream_main
    f.prepare(*args, "--no-fetch", "--accept-review-request", pending, status=4)
    commit(f.control, "accept review", "dwyanewang/rw-main-branches.txt")
    f.prepare(*args, "--no-fetch")
    assert f.g("rev-parse", "main") == f.upstream_main
    ok(run(f.control, "git", "merge-base", "--is-ancestor", newer, "rw-main"), 1)
    directory = f.runs / "frozen-review"
    has(read(directory, "preflight-stages.log"), "preflight:end exit=3", "preflight:end exit=4", "readiness:typecheck:end exit=0", "preflight:end exit=0")
    f.ready(paseo_build_run_id="frozen-review")
    assert read(directory, "requested-at").strip() == "1700000000"
    refreshes = read(directory, "main.refreshes").splitlines()
    assert len(refreshes) == 1
    has(refreshes[0], f"^{f.upstream_main} [0-9]+ initial$")


def missing_snapshot(f, case):
    run_id = "empty-snapshot" if case == 13 else "missing"
    directory = f.runs / run_id
    if case == 13:
        write(directory, "requested-at", "1700000000\n")
        write(directory, "main.snapshot", "")
        write(directory, "preflight-stages.log", "previous attempt\n")
    f.state.write_text("previous-state\n")
    has(f.prepare("--run-id", run_id, "--no-fetch", status=1).stderr, "unreadable main snapshot" if case == 13 else "snapshot")
    assert not f.state.exists() and f.g("rev-parse", "main") == f.reviewed
    if case == 13:
        assert read(directory, "requested-at") == "1700000000\n" and read(directory, "main.snapshot") == ""
        has(read(directory, "preflight-stages.log"), "^previous attempt\\n", "preflight:end exit=1")
        f.unlocked()


def ancestry(f, _case):
    args = ["--run-id", "ancestry"]
    pending = request(f.prepare(*args, status=3))
    newer = f.advance("later.txt", "newer upstream\n")
    git(f.feature, "fetch", "upstream")
    git(f.feature, "rebase", "upstream/main")
    base = f.g("rev-parse", "rw-base")
    has(f.prepare(*args, "--no-fetch", status=1).stderr, "feature/one introduces upstream .* beyond frozen main")
    assert f.g("rev-parse", "rw-base") == base and not f.state.exists()
    refreshed = request(f.prepare(*args, "--refresh-main", status=3))
    assert refreshed != pending
    refreshes = read(f.runs / "ancestry", "main.refreshes").splitlines()
    assert len(refreshes) == 2
    has(refreshes[0], f"^{f.upstream_main} [0-9]+ initial$")
    has(refreshes[1], f"^{newer} [0-9]+ refresh$")
    has(f.prepare(*args, "--no-fetch", "--accept-review-request", pending, status=1).stderr, "must equal current main")


def failed_readiness(f, _case):
    base, target = f.g("rev-parse", "rw-base"), f.g("rev-parse", "rw-main")
    f.env["PASEO_TEST_TYPECHECK_EXIT"] = "7"
    f.prepare("--run-id", "failed-check", status=7)
    log = read(f.runs / "failed-check", "preflight-stages.log")
    has(log, "readiness:build-server:end exit=0", "readiness:typecheck:end exit=7", "preflight:end exit=7")
    lacks(log, "readiness:stamp-write:start")
    assert not f.state.exists() and f.g("rev-parse", "rw-base") == base and f.g("rev-parse", "rw-main") == target
    assert git(f.build, "branch", "--show-current") == "rw-main"
    f.unlocked()


def pinned_review(f, _case):
    base = f.parent / "base"
    f.g("worktree", "add", base, "rw-base")
    write(base, "base.txt", "persistent feature\n")
    commit(base, "persistent feature", "base.txt")
    later = f.advance("later.txt", "later upstream\n")
    args = ["--run-id", "pinned"]
    pending = request(f.prepare(*args, "--main-commit", f.upstream_main[:9], status=3))
    assert f.g("rev-parse", "upstream/main") == later
    assert f.g("rev-parse", "main") == f.remote("main") == f.upstream_main
    has(pending.read_text(), f"^main\t{f.upstream_main}$")
    snapshot = read(f.runs / "pinned", "main.snapshot")
    has(snapshot, f"^{f.upstream_main} [0-9]+$")
    f.g("worktree", "remove", base)
    f.prepare(*args, "--no-fetch", "--accept-review-request", pending, status=4)
    commit(f.control, "accept pinned review", "dwyanewang/rw-main-branches.txt")
    result = f.prepare(*args, "--no-fetch")
    lacks(result.stdout, "main:fetch-")
    f.ready(main_after=f.upstream_main, rw_main_after=f.remote("rw-main"))
    assert read(f.runs / "pinned", "main.snapshot") == snapshot
    assert read(f.build, "base.txt") == "persistent feature\n"
    assert read(f.build, "feature.txt") == "feature\n"
    assert read(f.build, "upstream.txt") == "upstream\n"
    assert not (f.build / "later.txt").exists()
    ok(run(f.control, "git", "merge-base", "--is-ancestor", later, "rw-main"), 1)


def pinned_refresh(f, _case):
    checkout = f.parent / "main"
    f.g("worktree", "add", checkout, "main")
    args = ["--run-id", "refresh-pin"]
    first = request(f.prepare(*args, status=3))
    selected = f.advance("selected.txt", "selected\n")
    latest = f.advance("later.txt", "later\n")
    pending = request(f.prepare(*args, "--refresh-main", "--main-commit", selected.upper(), status=3))
    assert first != pending
    assert git(checkout, "rev-parse", "HEAD") == f.remote("main") == selected
    assert f.g("rev-parse", "upstream/main") == latest
    assert read(checkout, "selected.txt") == "selected\n" and not (checkout / "later.txt").exists()
    directory = f.runs / "refresh-pin"
    snapshot = read(directory, "main.snapshot")
    has(snapshot, f"^{selected} [0-9]+$")
    has(f.prepare(*args, "--main-commit", latest, status=1).stderr, "already has a snapshot")
    has(f.prepare(*args, "--refresh-main", "--main-commit", f.upstream_main, status=1).stderr, "cannot fast-forward")
    assert read(directory, "main.snapshot") == snapshot
    assert git(checkout, "rev-parse", "HEAD") == f.remote("main") == selected
    assert len(read(directory, "main.refreshes").splitlines()) == 2
    has(f.prepare(*args, "--no-fetch", "--accept-review-request", first, status=1).stderr, "must equal current main")


def invalid_pin(f, _case):
    args = ["--run-id", "invalid-pin", "--main-commit"]
    f.state.write_text("previous-state\n")
    for bad in ["", "HEAD", "123456", "0" * 41, "main~1", "--all"]:
        has(f.prepare(*args, bad, status=2).stderr, "hexadecimal commit ID")
    has(f.prepare(*args, f.reviewed, "--main-commit", f.reviewed, status=2).stderr, "only be specified once")
    has(f.prepare(*args, f.reviewed, "--no-fetch", status=2).stderr, "--no-fetch reuses")
    assert f.state.read_text() == "previous-state\n" and not f.runs.exists()
    # These two real Git blobs share a seven-digit SHA-1 prefix.
    for value in ["20738", "37901"]:
        blob = f.g("hash-object", "-w", write(f.parent, "blob", value))
        assert blob.startswith("65ba8ca")
    for value, reason in [("0" * 40, "not found"), ("65ba8ca", "ambiguous"), (blob, "not a commit"),
                          (f.g("rev-parse", "feature/one"), "outside upstream/main")]:
        has(f.prepare(*args, value, status=1).stderr, reason)
    assert not (f.runs / "invalid-pin/main.snapshot").exists()
    assert not f.state.exists() and not f.index.exists() and not f.log.exists()
    for name in ["main", "rw-base", "rw-main"]:
        assert f.g("rev-parse", name) == f.remote(name) == f.reviewed


def origin_ahead(f, _case):
    later = f.advance("later.txt", "already published\n")
    git(f.updater, "push", f.origin, "main:main")
    result = f.prepare("--run-id", "origin-ahead", "--main-commit", f.upstream_main, status=1)
    has(result.stderr, "origin/main .* cannot fast-forward")
    assert f.g("rev-parse", "main") == f.reviewed and f.remote("main") == later
    assert not (f.runs / "origin-ahead/main.snapshot").exists() and not f.state.exists()


CONTRACTS = [no_op, stamp, locked, recovery, recovery, recovery, recovery, invalid_request, record_review, invalid_request, semantic_review, frozen_request, missing_snapshot, missing_snapshot, ancestry, failed_readiness, pinned_review, pinned_refresh, invalid_pin, origin_ahead]
if __name__ == "__main__":
    case = int(sys.argv[1])
    with sandbox("paseo-prepare-contract-") as parent:
        CONTRACTS[case](Fixture(parent, case), case)
