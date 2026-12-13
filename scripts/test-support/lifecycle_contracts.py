"""Public rw-base contracts exercised against isolated real Git worktrees."""
import os
import re
import sys
from pathlib import Path
from build_fixture import (
    add_remotes, clone_repo, commit, copy_controls, executable, faulting_chmod,
    git, has, lacks, mise_fixture, npm_fixture, ok, read, run, sandbox, seed, write,
)

PATCH = "patches/example+1.0.0.patch"
PRIMARY = ["--feature", "feature-one", "--branch", "feature/one"]


def patch(target, old, change, hunk=1):
    file = "node_modules/example/" + target
    return f"diff --git a/{file} b/{file}\n--- a/{file}\n+++ b/{file}\n@@ -{hunk} +{hunk} @@\n-{old}\n+{change}\n"


class Fixture:
    def __init__(self, root, case):
        self.root, self.control, self.build = root, root / "control", root / "build"
        self.bin, self.state = root / "bin", self.build / ".dev/lifecycle-ready.env"
        self.bin.mkdir()
        seed(self.control, ignore=".dev/\nnode_modules/\n", package_json={"name": "fixture"}, message="seed", files={
            "shared.txt": "seed\n",
            "scripts/postinstall-patches.mjs": 'const patchedPackages = [\n  { cwd: ".", nodeModulesPath: "node_modules/example", patchPrefix: "example+" },\n];\n',
        })
        self.initial = self.g("rev-parse", "main")
        self.heads = {}
        for name in ["one", "two"]:
            self.g("switch", "-c", "feature/" + name)
            if name == "two" and case in [16, 21, 22]:
                files = {"shared.txt": "feature two\n"}
            else:
                files = {f"feature-{name}.txt": name + "\n"}
            if name == "one" and case in [13, 14, 15, 17]:
                files[PATCH] = patch("android/build.gradle", "ndkVersion = old", "ndkVersion = new")
            self.commit_files(self.control, files, "feat: feature " + name)
            self.heads[name] = self.g("rev-parse", "HEAD")
            self.g("switch", "main")
        self.upstream, self.origin = root / "upstream.git", root / "origin.git"
        add_remotes(self.control, {"upstream": self.upstream, "origin": self.origin}, fetch=True)
        self.g("branch", "rw-main", "main")
        self.g("push", "origin", "rw-main:rw-main")
        for directory, branch in [(self.build, "rw-main"), (root / "feature-one", "feature/one"), (root / "feature-two", "feature/two")]:
            self.g("worktree", "add", directory, branch)
        self.g("switch", "-c", "chore/build-paseo")
        self.tools = self.control / "dwyanewang"
        copy_controls(self.tools)
        write(self.tools, "rw-main-branches.txt", "# Empty overlays\n")
        commit(self.control, "chore: add rw-base controls", "dwyanewang")
        npm_fixture(self.bin / "npm", "lifecycle")
        self.mise_log = root / "mise-calls.log"
        mise_fixture(self.bin / "mise", log_env="PASEO_TEST_MISE_CALL_LOG")
        faulting_chmod(self.bin / "chmod", basename_env="PASEO_TEST_FAIL_STATE_BASENAME", status=9)
        self.env = {"PATH": str(self.bin) + ":" + os.environ["PATH"], "PASEO_TEST_MISE_CALL_LOG": str(self.mise_log)}

    def g(self, *args):
        return git(self.control, *args)

    def manage(self, action, *args, status=0, env=None):
        return ok(run(self.control, "bash", self.tools / "manage-rw-base.sh", "--build-root", self.build, "--push", action, *args, env={**self.env, **(env or {})}), status)

    def rebuild(self, *args, status=0):
        return ok(run(self.control, "bash", self.tools / "rebuild-rw-main.sh", "--build-root", self.build, *args, env=self.env), status)

    def promote(self):
        self.manage("promote", *(arg for name in ["one", "two"] for arg in ["--feature", "feature-" + name, "--branch", "feature/" + name]))

    def refs(self, **expected):
        for ref, head in expected.items():
            assert self.g("rev-parse", ref.replace("_", "-")) == head

    def published(self):
        for branch in ["rw-base", "rw-main"]:
            assert self.g("rev-parse", branch) == self.g("rev-parse", "origin/" + branch)

    def commit_files(self, root, files, message):
        for file, value in files.items():
            write(root, file, value)
        commit(root, message, *files)

    def advance(self, label, files=None, synchronize=False):
        root = clone_repo(self.upstream, self.root / ("upstream-" + label))
        self.commit_files(root, files or {label + ".txt": label + "\n"}, "feat: " + label)
        head = git(root, "rev-parse", "HEAD")
        git(root, "push", "origin", "main")
        if synchronize:
            self.g("fetch", "upstream")
            self.g("branch", "-f", "main", "upstream/main")
            self.g("push", "origin", "main:main")
            self.g("fetch", "origin")
        return head

    def source(self, branch, files, start="rw-base", empty=False):
        root = self.root / branch.replace("/", "-")
        self.g("branch", branch, start)
        self.g("worktree", "add", root, branch)
        if empty:
            git(root, "commit", "--allow-empty", "-m", "chore: " + branch)
        else:
            self.commit_files(root, files, "feat: " + branch)
        git(root, "push", "-u", "origin", branch)
        return root

    def snapshot(self, run_id):
        directory = self.build / ".dev/build-paseo-runs" / run_id
        main = self.g("rev-parse", "main")
        write(directory, "requested-at", "1700000000\n")
        write(directory, "main.snapshot", main + " 1700000001\n")
        return main, directory

    def state_fields(self, **fields):
        has(self.state.read_text(), *(re.escape(key + "=" + str(value)) + r"(?:\n|$)" for key, value in fields.items()))


def operation(result):
    match = re.search(r"^PASEO_RW_BASE_OPERATION=(.+)$", result.stdout, re.M)
    assert match, result.stdout
    request = Path(match[1])
    return request, request.parent, request.parent / "worktree"


def review(request, root):
    file = request.parent / "conflict-review.tsv"
    value = file.read_text().replace("resolution-tree\tTODO\tTODO", "resolution-tree\t" + git(root, "write-tree") + "\tpreserved both behaviors").replace("\tTODO", "\treviewed")
    file.write_text(value)


def require_evidence(f, request):
    file = request.parent / "conflict-review.tsv"
    complete = file.read_text()
    file.write_text("\n".join(line for line in complete.split("\n") if not line.startswith("upstream\t")))
    result = f.manage("continue", "--operation", request, status=1)
    has(result.stderr, "conflict review is missing required evidence")
    file.write_text(complete)


def promotion(f, case):
    if case == 0:
        f.promote()
        assert [read(f.build, f"feature-{name}.txt") for name in ["one", "two"]] == ["one\n", "two\n"]
        f.published()
        f.manage("status")
        assert f.g("log", "--first-parent", "--format=%(trailers:key=Paseo-Base-Action,valueonly)", "rw-base").splitlines().count("promote") == 2
        return
    run_id, label = "frozen-lifecycle", "fresh-upstream" if case == 3 else "later-upstream"
    frozen, directory = f.snapshot(run_id) if case == 2 else (None, None)
    newer = f.advance(label) if case in [2, 3] else None
    if frozen:
        f.g("fetch", "upstream")
    result = f.manage("promote", *PRIMARY, "--state-file", f.state, *(["--run-id", run_id] if frozen else []))
    main = frozen or newer or f.initial
    f.refs(main=main, **{"origin/main": main})
    f.state_fields(paseo_preflight_status="ready", main_after=main)
    if frozen:
        f.refs(**{"upstream/main": newer})
        assert not (f.build / (label + ".txt")).exists()
        f.state_fields(paseo_build_run_id=run_id, paseo_build_requested_at=1700000000, paseo_build_frozen_at=1700000001)
        has(read(directory, "preflight-stages.log"), "lifecycle:main-reuse snapshot=" + frozen)
    elif newer:
        assert read(f.build, label + ".txt") == label + "\n"
    else:
        has(result.stdout, "PASEO_PREFLIGHT_STATE_FILE=")
        f.state_fields(build_starting_branch="rw-main", rw_base_rebuilt=1, rw_main_rebuilt=1, dependencies_reinstalled=0, rw_base_after=f.g("rev-parse", "rw-base"), rw_main_after=f.g("rev-parse", "rw-main"), control_head=f.g("rev-parse", "HEAD"))
        assert f.state.stat().st_mode & 0o777 == 0o600
        assert not list(f.state.parent.glob("lifecycle-ready.env.tmp.*"))
        assert f.mise_log.read_text().splitlines() == ["install", "activate bash"]


def review_coordinates(_f, _case):
    for mode in ["main", "head"]:
        with sandbox("paseo-lifecycle-coordinate-") as root:
            f = Fixture(root, 4)
            write(f.tools, "rw-main-branches.txt", f"feature/one # Personal branch # reviewed-main:{f.initial} # reviewed-head:{f.heads['one']}\n")
            commit(f.control, "chore: add reviewed overlay", "dwyanewang/rw-main-branches.txt")
            before = f.g("rev-parse", "rw-main")
            if mode == "main":
                newer = f.advance("review-gate-upstream")
                args, expected = [], "has not been reviewed against"
            else:
                f.commit_files(f.root / "feature-one", {"later.txt": "unreviewed source change\n"}, "feat: advance overlay")
                git(f.root / "feature-one", "push", "origin", "feature/one")
                f.snapshot("lifecycle-review-gate")
                args, expected = ["--run-id", "lifecycle-review-gate", "--state-file", f.state], r"feature/one head .*has not completed semantic review"
            has(f.manage("promote", *PRIMARY, *args, status=1).stderr, expected)
            f.refs(rw_main=before)
            assert not list((f.root / ".paseo-rw-base-operations").iterdir())
            if mode == "main":
                f.refs(main=newer)
            else:
                assert not f.state.exists()


def publication_recovery(f, case):
    before = f.g("rev-parse", "rw-main")
    if case == 6:
        executable(f.bin / "git", '''#!/usr/bin/env bash
if [[ "${1:-}" == ls-remote && "${PASEO_TEST_FAIL_PUBLICATION_NETWORK:-0}" == 1 ]]; then
  for progress in "$PASEO_TEST_OPERATION_ROOT"/*/progress.env; do
    if [[ -f "$progress" ]] && grep -q '^rw_main_operation_phase=publishing$' "$progress"; then
      printf '%s\\n' 'Connection closed by test peer port 22' >&2; exit 128
    fi
  done
fi
exec /usr/bin/git "$@"
''')
        f.env["PASEO_TEST_OPERATION_ROOT"] = str(f.root / ".paseo-rw-main-operations")
        env, status = {"PASEO_TEST_FAIL_PUBLICATION_NETWORK": "1"}, 128
    else:
        env, status = {"PASEO_TEST_FAIL_STATE_BASENAME": f.state.name}, 1
    result = f.manage("promote", *PRIMARY, "--state-file", f.state, status=status, env=env)
    request, _, _ = operation(result)
    child = Path(read(f.build, ".dev/rw-main-operation").strip())
    assert request.is_file() and not f.state.exists()
    if case == 5:
        has(result.stderr, "could not write ready state")
        assert child.is_file() and read(f.build, "feature-one.txt") == "one\n"
        has(result.stdout, "PASEO_RW_MAIN_OPERATION=" + re.escape(str(child)))
        f.published()
    else:
        has(result.stderr, "Connection closed by test peer")
        has(result.stdout, r"rebuild or publication failed.*128", "continue --operation")
        lacks(result.stdout, "Candidate validation failed|fix the source or abort")
        f.refs(rw_main=before)
        assert git(f.origin, "rev-parse", "rw-main") == before
        has(read(child.parent, "progress.env"), "rw_main_operation_phase=publishing")
        f.manage("abort", "--operation", request, status=1)
        assert request.exists()
    f.manage("continue", "--operation", request, "--state-file", f.state)
    assert f.state.exists() and not request.exists()
    has(read(child.parent, "result"), "^completed ")
    assert not (child.parent / "worktree").exists() and not (f.build / ".dev/rw-main-operation").exists()


def adoption(f, case):
    f.promote()
    if case == 9:
        has(f.manage("maintain", *PRIMARY, "--adopt-commit", f.initial, status=1).stderr, "not currently UNMANAGED on rw-base")
        return
    root = f.root / "direct-rw-base"
    f.g("worktree", "add", root, "rw-base")
    f.commit_files(root, {"direct.txt": "historical implementation\n"}, "fix(android): direct history")
    direct = git(root, "rev-parse", "HEAD")
    if case == 7:
        f.manage("status")
        has(f.manage("maintain", *PRIMARY, status=1).stderr, "unmanaged rw-base first-parent commits", direct)
    else:
        f.g("worktree", "remove", root)
        f.source("maintenance/adoption", {"feature-one-fix.txt": "reconciled\n"})
        f.manage("maintain", "--feature", "feature-one", "--branch", "maintenance/adoption", "--adopt-commit", direct)
        lacks(f.manage("status").stdout, "UNMANAGED")
        assert f.g("log", "-1", "--format=%(trailers:key=Paseo-Base-Adopted-Commit,valueonly)", "rw-base") == direct


def maintenance(f, case):
    f.promote()
    if case == 10:
        for name in ["one", "two"]:
            f.source("maintenance/" + name, {f"feature-{name}-fix.txt": name + " fix\n"})
        args = [arg for name in ["one", "two"] for arg in ["--feature", "feature-" + name, "--branch", "maintenance/" + name]]
        has(f.manage("maintain", *args, "--adopt-commit", f.initial, status=1).stderr, "--adopt-commit requires a single --feature")
        f.manage("maintain", *args)
        status = f.manage("status").stdout
        for name in ["one", "two"]:
            assert f"feature-{name}\tactive\tsource=maintenance/{name}@{f.g('rev-parse', 'maintenance/' + name)}\tintegrations=2" in status
            assert read(f.build, f"feature-{name}-fix.txt") == name + " fix\n"
        has(f.manage("promote", *PRIMARY, status=1).stderr, "feature is already active")
    elif case == 11:
        f.source("maintenance/conflict", {"shared.txt": "maintenance behavior\n"})
        head = f.advance("maintenance-conflict", {"shared.txt": "upstream behavior\n"}, True)
        request, directory, root = operation(f.manage("maintain", "--feature", "feature-one", "--branch", "maintenance/conflict", status=5))
        has(read(directory, "conflict-review.tsv"), "upstream\tshared\\.txt\t" + head + "\tTODO")
        write(root, "shared.txt", "upstream behavior\nmaintenance behavior\n")
        git(root, "add", "shared.txt")
        review(request, root)
        require_evidence(f, request)
        f.manage("continue", "--operation", request)
        assert read(f.build, "shared.txt") == "upstream behavior\nmaintenance behavior\n"
    else:
        f.advance("updater", {"upstream.txt": "new upstream\n"}, True)
        f.rebuild("--push")
        assert [read(f.build, file) for file in ["upstream.txt", "feature-one.txt", "feature-two.txt"]] == ["new upstream\n", "one\n", "two\n"]
        status = f.manage("status").stdout
        has(status, "feature-one\tactive", "feature-two\tactive")
        lacks(status, "UNMANAGED")


def patch_resolution(f, case):
    f.promote()
    value = patch("android/build.gradle", "minSdk = old", "minSdk = new", 2) if case == 17 else patch("src/web.ts", "registry = old", "registry = new")
    f.advance("patch", {PATCH: value}, True)
    f.source("feature/three", {"feature-three.txt": "three\n"}, "main")
    request, directory, root = operation(f.manage("promote", "--feature", "feature-three", "--branch", "feature/three", status=5))
    if case == 15:
        f.advance("continue-drift")
        has(f.manage("continue", "--operation", request, status=1).stderr, "upstream/main moved since the operation was created")
        assert request.exists()
        return
    if case == 13:
        has(read(directory, "conflict.env"), "conflict_phase=sync", "conflict_ours=[0-9a-f]{40}", "conflict_theirs=[0-9a-f]{40}", "conflict_base=[0-9a-f]{40}", r"conflict_statuses=\( AA \)", r"conflict_stage2_blobs=\( [0-9a-f]{40} \)", r"conflict_stage3_blobs=\( [0-9a-f]{40} \)")
        assert (directory / "conflict-ls-files-u.txt").exists()
        has(read(directory, "conflict-patch-targets.env"), "node_modules/example/android/build\\.gradle", "node_modules/example/src/web\\.ts")
        has(read(directory, "conflict-review.tsv"), r"upstream\tpatches/example\+1\.0\.0\.patch\t[0-9a-f]{40}\tTODO")
    if case == 14:
        assert git(root, "diff", "--name-only", "--diff-filter=U") == ""
        has(git(root, "show", ":" + PATCH), "node_modules/example/android/build\\.gradle", "node_modules/example/src/web\\.ts")
    else:
        write(root, PATCH, f.g("show", "main:" + PATCH) + "\n")
        git(root, "add", PATCH)
    review(request, root)
    if case == 14:
        require_evidence(f, request)
        f.manage("continue", "--operation", request)
        has(read(f.build, PATCH), "node_modules/example/android/build\\.gradle", "node_modules/example/src/web\\.ts")
    else:
        patterns = ["drops patch change from stage 2 target", "target node_modules/example/android/build\\.gradle:"] if case == 17 else ["drops patch target", "node_modules/example/android/build\\.gradle"]
        has(f.manage("continue", "--operation", request, status=1).stderr, *patterns)
        assert request.exists()


def retirement(f, case):
    f.promote()
    before = None
    if case == 19:
        f.source("maintenance/two", {}, empty=True)
        f.manage("maintain", "--feature", "feature-two", "--branch", "maintenance/two")
        before = f.g("rev-parse", "rw-base")
        assert f.g("rev-parse", before + "^{tree}") == f.g("rev-parse", before + "^1^{tree}")
    elif case == 20:
        f.advance("absorbed-feature", {"feature-two.txt": "two\n"})
    f.manage("retire", "--feature", "feature-one", "--replacement", "upstream#123")
    assert not (f.build / "feature-one.txt").exists() and read(f.build, "feature-two.txt") == "two\n"
    status = f.manage("status").stdout
    has(status, "feature-one\tretired[^\n]*replacement=upstream#123", "feature-two\tactive")
    if before:
        assert f.g("rev-parse", "rw-base^1") == before
        assert f.g("rev-parse", "rw-base") == f.g("rev-parse", "origin/rw-base")
        has(status, "feature-two\tactive[^\n]*integrations=2")


def retirement_conflict(f, case):
    f.promote()
    base, target = f.g("rev-parse", "rw-base"), f.g("rev-parse", "rw-main")
    head = f.advance("replace-shared", {"shared.txt": "upstream\n"}, True)
    frozen, _directory = f.snapshot("run-bound-continue") if case == 16 else (None, None)
    args = [] if case == 21 else ["--state-file", f.state]
    if frozen:
        args += ["--run-id", "run-bound-continue"]
    request, directory, root = operation(f.manage("retire", "--feature", "feature-one", "--replacement", "upstream-refactor", *args, status=5))
    if case == 21:
        assert request.exists()
        f.refs(rw_base=base, rw_main=target)
        f.manage("abort", "--operation", request)
        assert not request.exists()
        f.refs(rw_base=base, rw_main=target)
        return
    if frozen:
        has(request.read_text(), "operation_run_id=run-bound-continue")
        later = f.advance("after-conflict")
        f.g("fetch", "upstream")
    else:
        has(request.read_text(), "operation_state_file=" + re.escape(str(f.state)))
        assert not f.state.exists()
        has(read(directory, "conflict-review.tsv"), "upstream\tshared\\.txt\t" + head + "\tTODO")
    write(root, "shared.txt", "feature two\n")
    git(root, "add", "shared.txt")
    review(request, root)
    if not frozen:
        require_evidence(f, request)
    f.manage("continue", "--operation", request)
    assert read(f.build, "shared.txt") == "feature two\n"
    if frozen:
        f.refs(main=frozen, **{"upstream/main": later})
        f.state_fields(paseo_build_run_id="run-bound-continue", paseo_build_requested_at=1700000000, paseo_build_frozen_at=1700000001)
    else:
        assert not request.exists() and not (f.build / "feature-one.txt").exists()
        f.state_fields(paseo_preflight_status="ready", rw_main_after=f.g("rev-parse", "rw-main"))
        has(f.manage("status").stdout, "feature-one\tretired", "feature-two\tactive")


def child_conflict(f, case):
    target = f.g("rev-parse", "rw-main")
    f.g("switch", "-c", "overlay/conflict", "main")
    f.commit_files(f.control, {"feature-one.txt": "overlay replacement\n"}, "feat: conflicting overlay")
    head = f.g("rev-parse", "HEAD")
    f.g("switch", "chore/build-paseo")
    write(f.tools, "rw-main-branches.txt", f"overlay/conflict # Personal branch # reviewed-main:{f.g('rev-parse', 'main')} # reviewed-head:{head}\n")
    commit(f.control, "chore: add reviewed conflicting overlay", "dwyanewang/rw-main-branches.txt")
    request, _, _ = operation(f.manage("promote", *PRIMARY, "--state-file", f.state, status=6))
    index = f.build / ".dev/rw-main-operation"
    assert index.exists()
    child = Path(index.read_text().strip())
    has(f.manage("abort", "--operation", request, status=1).stderr, "abort the child first")
    assert request.exists() and index.read_text().strip() == str(child)
    if case == 24:
        f.rebuild("--abort-operation", child)
        assert not index.exists()
        has(read(child.parent, "result"), "^aborted ")
        f.manage("abort", "--operation", request)
        assert not request.exists() and not f.state.exists()
        f.refs(rw_main=target)
    else:
        root = child.parent / "worktree"
        write(root, "feature-one.txt", "one\noverlay replacement\n")
        git(root, "add", "feature-one.txt")
        review(child, root)
        f.manage("continue", "--operation", request)
        assert not request.exists() and not index.exists()
        f.state_fields(paseo_preflight_status="ready")
        assert read(f.build, "feature-one.txt") == "one\noverlay replacement\n"


CONTRACTS = [promotion] * 4 + [review_coordinates] + [publication_recovery] * 2 + [adoption] * 3 + [maintenance] * 3 + [patch_resolution] * 3 + [retirement_conflict, patch_resolution] + [retirement] * 3 + [retirement_conflict] * 2 + [child_conflict] * 2
if __name__ == "__main__":
    case = int(sys.argv[1])
    with sandbox("paseo-rw-base-lifecycle-") as root:
        CONTRACTS[case](Fixture(root, case), case)
