"""Isolated product histories and public invariants for semantic-review integration tests."""
from contextlib import contextmanager
from pathlib import Path
import os
import re
import shlex
from types import SimpleNamespace
from build_fixture import PROJECT, commit, copy_controls, executable, git, has, lacks, mise_fixture, npm_fixture, ok, read, run, sandbox, seed, write

MANIFEST = "dwyanewang/rw-main-branches.txt"
RESOLUTION = "upstream implementation\nfeature implementation\n"


def cli(options):
    if isinstance(options, (tuple, list)):
        return list(options)
    args = []
    for name, value in (options or {}).items():
        args.append("--" + re.sub(r"[A-Z]", lambda m: "-" + m[0].lower(), name))
        if value is not True:
            args.extend(value if isinstance(value, list) else [value])
    return args


def present(*files):
    assert all(Path(file).exists() for file in files), files


def absent(*files):
    assert not any(Path(file).exists() for file in files), files


def field(result, name):
    match = re.search(r"^" + name + r"=(.+)$", result.stdout, re.M)
    assert match, result.stdout + result.stderr
    return Path(match[1])


class Operation:
    def __init__(self, fixture, result=None, *, request=None):
        self.fixture = fixture
        self.request = Path(request) if request is not None else field(result, "PASEO_RW_MAIN_OPERATION")
        self.directory = self.request.parent
        self.worktree = self.directory / "worktree"

    def git(self, *args):
        return git(self.worktree, *args)

    def read(self, relative):
        return read(self.worktree, relative)

    def journal(self, relative):
        return read(self.directory, relative)

    def resolve(self, content=RESOLUTION, relative=None, reason="preserved both behaviors"):
        relative = relative or self.fixture.conflictPath
        write(self.worktree, relative, content)
        self.git("add", relative)
        review = self.directory / "conflict-review.tsv"
        text = review.read_text().replace("resolution-tree\tTODO\tTODO", f"resolution-tree\t{self.git('write-tree')}\t{reason}")
        review.write_text(text.replace("\tTODO", "\t" + reason))
        return self

    def resume(self, status=0, **options):
        return self.fixture.rebuild(options or {"dryRun": True}, status=status)

    def selected(self):
        calls = self.fixture.calls("exec -- vitest run ")
        return sorted(file for call in calls for file in call[len("exec -- vitest run "):-len(" --bail=1")].split())


class Fixture:
    def __init__(self, root, **options):
        self.root, self.buildRoot = root, root
        self.options = {"advanceMain": True, "conflictPath": "shared.txt", "extraRelatedTests": 0, "unrelatedTests": 0, **options}
        self.conflictPath = self.options["conflictPath"]
        seed(root, workspaces=["app", "highlight", "relay", "protocol", "client", "server", "cli"], files={
            "seed.txt": "seed\n", "packages/app/vitest.config.ts": "export default {};\n", "packages/server/vitest.config.ts": "export default {};\n"})
        directory, stem = Path(self.conflictPath).parent, Path(self.conflictPath).stem
        suffixes = [] if options.get("withoutRelatedTest") else ["test.ts"]
        if options.get("platformRelatedTests"):
            suffixes += ["posix.test.ts", "windows-shell.test.ts"]
        suffixes += [f"variant-{index}.test.ts" for index in range(self.options["extraRelatedTests"])]
        if options.get("excludedRelatedTests"):
            suffixes += ["e2e.test.ts", "browser.test.ts", "real.e2e.test.ts", "local.e2e.test.ts"]
        for suffix in suffixes:
            write(root, directory / f"{stem}.{suffix}", "// targeted regression\n")
        if options.get("emptyConflictingOverlay"):
            write(root, "shared.txt", "shared base text\n")
        commit(root, "seed", ".")
        self.reviewedMain = git(root, "rev-parse", "main")
        git(root, "switch", "-c", "feature/one")
        path, content = self.variant(False)
        write(root, path, content)
        git(root, "add", path)
        if options.get("modifyExtraRelatedTests"):
            for index in range(self.options["extraRelatedTests"]):
                path = directory / f"{stem}.variant-{index}.test.ts"
                write(root, path, f"// feature regression {index}\n")
                git(root, "add", path)
        for index in range(self.options["unrelatedTests"]):
            path = f"unrelated/widget-{index}.test.ts"
            write(root, path, f"// unrelated regression {index}\n")
            git(root, "add", path)
        git(root, "commit", "-m", "feat: feature one")
        self.reviewedFeatureHead = git(root, "rev-parse", "HEAD")
        if options.get("advanceFeature"):
            write(root, "feature-update.txt", "updated feature\n")
            commit(root, "feat: update feature one", "feature-update.txt")
        self.featureHead = git(root, "rev-parse", "HEAD")
        git(root, "switch", "main")
        if self.options["advanceMain"]:
            path, content = self.variant(True)
            write(root, path, content)
            commit(root, "feat: upstream implementation (#99)", path)
        self.currentMain = git(root, "rev-parse", "main")
        self.secondFeatureHead = self.branch("feature/two", {"feature-two.txt": "feature two\n"}, return_to="main") if options.get("secondBranch") else None
        git(root, "branch", "rw-base", "main")
        git(root, "switch", "-c", "chore/build-paseo")
        self.controls, self.bin = root / "dwyanewang", root / ".git/test-bin"
        copy_controls(self.controls)
        copy_controls(self.bin)
        self.manifestPath = root / MANIFEST
        kind = "PR #1" if options.get("prState") else "Personal branch"
        lines = [f"feature/one # {kind} # reviewed-main:{self.reviewedMain} # reviewed-head:{self.reviewedFeatureHead}"]
        if self.secondFeatureHead:
            baseline = self.reviewedMain if options.get("secondPending") else self.currentMain
            kind = "PR #2" if options.get("secondPr") else "Personal branch"
            lines += [f"feature/two # {kind} # reviewed-main:{baseline} # reviewed-head:{self.secondFeatureHead}"]
        self.manifestPath.write_text("# Test manifest\n\n" + "\n".join(lines) + "\n")
        self.ghCallLog = root / ".git/gh-calls.log"
        identity = options.get("prIdentity", dict(branch="feature/one", owner="dwyanewang"))
        rows = [("1", options.get("prState", "OPEN"), identity["branch"], identity["owner"], self.currentMain if options.get("prState") == "MERGED" else "", "Feature one", "https://example.test/pr/1")]
        if options.get("secondPr"):
            rows += [("2", "OPEN", "feature/two", "dwyanewang", "", "Feature two", "https://example.test/pr/2")]
        if options.get("replacementPr") is not None:
            replacement = options["replacementPr"]
            rows += [("3", "OPEN", replacement.get("branch", "feature/one"), replacement.get("owner", "dwyanewang"), "", "Replacement", "https://example.test/pr/3")]
        payload = "".join("\x1f".join(row) + "\n" for row in rows)
        executable(self.bin / "gh", '#!/usr/bin/env bash\nprintf "call\\n" >>"$GH_CALL_LOG"\nprintf %s ' + shlex.quote(payload) + "\n")
        mise_fixture(self.bin / "mise")
        npm_fixture(self.bin / "npm", "review")
        executable(self.bin / "diff", '#!/usr/bin/env bash\nset -euo pipefail\nif [[ -n "${PASEO_TEST_MOVE_REF_ON_DIFF:-}" ]]; then git update-ref "$PASEO_TEST_MOVE_REF_ON_DIFF" "$PASEO_TEST_MOVE_REF_TO"; fi\nexec /usr/bin/diff "$@"\n')
        self.npmCallLog, self.npmCwdCallLog, self.npmLocaleCallLog = [root / ".git" / name for name in ("npm-calls.log", "npm-cwd-calls.log", "npm-locale-calls.log")]
        self.env = dict(GH_CALL_LOG=self.ghCallLog, NPM_CALL_LOG=self.npmCallLog, NPM_CWD_CALL_LOG=self.npmCwdCallLog, NPM_LOCALE_CALL_LOG=self.npmLocaleCallLog,
                        PASEO_EXPO_ROUTER_TYPES_HELPER=self.bin / "refresh-expo-router-types.mjs", PASEO_TEST_BUILD_ROOT=root,
                        PASEO_PATCHED_DEPENDENCIES_HELPER=self.bin / "prepare-patched-dependencies.mjs", PASEO_DEPENDENCY_INSTALL_STATE_HELPER=self.bin / "dependency-install-state.mjs", PATH=f"{self.bin}:{os.environ['PATH']}")
        if options.get("cache"):
            self.env["PASEO_REVIEW_CACHE_DIR"] = root / ".git/review-cache"
        commit(root, "chore: add rw-main controls", "dwyanewang")

    def variant(self, upstream):
        source = "upstream" if upstream else "feature"
        options = self.options
        if options.get("largeConflictingOverlay"):
            return self.conflictPath, (source + " text line\n") * 45_000
        if options.get("emptyConflictingOverlay"):
            return self.conflictPath, "upstream non-empty text\n" if upstream else ""
        if options.get("binaryConflictingOverlay"):
            return "shared.bin", bytes([0, 9, 8, 7] if upstream else [0, 1, 2, 3])
        if options.get("patchConflictingOverlay"):
            target = f"node_modules/example/src/{source}.ts"
            return "patches/example+1.0.0.patch", f"diff --git a/{target} b/{target}\n--- a/{target}\n+++ b/{target}\n@@ -1 +1 @@\n-old\n+{source}\n"
        if options.get("patchEquivalent"):
            return "shared.txt", "same\n"
        if options.get("conflictingOverlay"):
            return self.conflictPath, source + " implementation\n"
        return source + ".txt", source + "\n"

    def git(self, *args):
        return git(self.root, *args)

    def read(self, relative):
        return read(self.root, relative)

    def write(self, relative, content):
        return write(self.root, relative, content)

    def commit(self, message, *files):
        commit(self.root, message, *files)

    def branch(self, name, files, base="main", return_to="chore/build-paseo"):
        self.git("switch", "-c", name, base)
        for file, content in files.items():
            self.write(file, content)
        self.commit("test: add feature", *files)
        head = self.git("rev-parse", "HEAD")
        self.git("switch", return_to)
        return head

    def replace(self, before, after):
        self.manifestPath.write_text(self.manifestPath.read_text().replace(before, after, 1))

    def change(self, name, files, review=False):
        branch = self.git("branch", "--show-current")
        previous = self.git("rev-parse", name)
        self.git("switch", name)
        for file, content in files.items():
            self.write(file, content)
        self.commit("test: change feature", *files)
        head = self.git("rev-parse", "HEAD")
        self.git("switch", branch)
        if review:
            self.replace("reviewed-head:" + previous, "reviewed-head:" + head)
        return head

    def manifest(self, lines):
        self.manifestPath.write_text("\n".join(lines) + "\n")
        self.commit("test: update manifest", MANIFEST)

    def refs(self):
        names = ["HEAD", "main", "rw-base"] + self.git("for-each-ref", "--format=%(refname:short)", "refs/heads/feature/").splitlines()
        return {name: self.git("rev-parse", name) for name in names}

    def execute(self, script, options=None, status=0, env=None):
        before, worktrees = self.refs(), self.git("worktree", "list", "--porcelain")
        active_env = {**self.env, **(env or {})}
        result = ok(run(self.root, "bash", self.controls / script, "--build-root", self.buildRoot, *cli(options), env=active_env) if script == "rebuild-rw-main.sh" else run(self.root, "bash", self.controls / script, *cli(options), env=active_env), status)
        publishing = script == "rebuild-rw-main.sh" and "--dry-run" not in cli(options) and not any(flag in cli(options) for flag in ("--operation-status", "--abort-operation", "--confirm-operation"))
        completed = publishing and result.returncode == 0 and self.root == self.buildRoot
        for name, head in before.items():
            if publishing and name == "rw-base" or name == "feature/one" and active_env.get("PASEO_TEST_MOVE_REF_ON_DIFF"):
                continue
            expected = self.git("rev-parse", "rw-main") if completed and name == "HEAD" else head
            assert self.git("rev-parse", name) == expected, name
        assert self.git("branch", "--show-current") == ("rw-main" if completed else "chore/build-paseo")
        if script == "sync-rw-main-branches.sh":
            assert self.git("worktree", "list", "--porcelain") == worktrees
        self.last = result
        return result

    def sync(self, options=None, status=0, env=None):
        return self.execute("sync-rw-main-branches.sh", options, status, env)

    def review(self, options=None):
        before = self.manifestPath.read_text()
        result = self.sync(options, 3)
        assert self.manifestPath.read_text() == before
        request = field(result, "PASEO_REVIEW_REQUEST_FILE")
        assert re.fullmatch(r"[0-9a-f]{40}\.tsv", request.name)
        return request

    def accept(self, request, status=0, **options):
        return self.sync(dict(acceptReviewRequest=request, **options), status)

    def rebuild(self, options=None, status=0, env=None):
        return self.execute("rebuild-rw-main.sh", options or {"dryRun": True}, status, env)

    def open(self, options=None):
        self.replace("reviewed-main:" + self.reviewedMain, "reviewed-main:" + self.currentMain)
        self.commit("accept conflicting overlay", MANIFEST)
        return Operation(self, self.rebuild(options, status=6))

    def calls(self, prefix=""):
        return [line for line in self.npmCallLog.read_text().splitlines() if line.startswith(prefix)]


@contextmanager
def fixture(**options):
    with sandbox("paseo-review-contract-") as root:
        yield Fixture(root, **options)
