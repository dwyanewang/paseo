"""Artifact integration contracts: real Git worktrees and controllable external tools."""
import json
import os
from pathlib import Path
import re
import shlex
import signal
import sys
from types import SimpleNamespace
from build_fixture import (PROJECT, commit, copy_controls, executable, faulting_chmod,
                           git, has, held_lock, lacks, mise_fixture, npm_fixture, ok,
                           read, run, sandbox, seed, write)

CASES = {}
TERMINAL = "packages/app/src/terminal/webview/terminal-emulator-webview-html.ts"
PROTOCOL = "packages/protocol/dist/messages.js"
VERSION = "1.2.3-beta.4"
TOOLS = Path(__file__).with_name("artifact-tools.py")


def case(name, **options):
    def register(action):
        CASES[name] = (action, options)
        return action
    return register


def cli(options):
    args = []
    for key, value in options.items():
        args.append("--" + key.replace("_", "-"))
        if value is not True:
            args.extend(map(str, value if isinstance(value, list) else [value]))
    return args


def present(*files):
    for file in files:
        assert Path(file).exists(), str(file)


def absent(*files):
    for file in files:
        assert not Path(file).exists(), str(file)


def equals(file, content):
    assert Path(file).read_text() == content, str(file)


def ordered(log, values):
    indices = [log.find(value) for value in values]
    assert all(index >= 0 for index in indices) and indices == sorted(set(indices)), log


def between(log, value, start="profile|android-metro-hermes", end="serve|8800 10800"):
    assert 0 <= log.find(start) < log.find(value) < log.find(end), log


class Fixture:
    def __init__(self, parent, *, patch=False, terminal=True, layout="legacy", rebuilt=0):
        self.parent, self.control, self.build = parent, parent / "control", parent / "build"
        self.feature, self.bin = parent / "feature-local", parent / "bin"
        self.log, self.state = parent / "commands.log", self.build / ".dev/preflight.env"
        self.stamp = self.build / ".dev/build-paseo-server-build.env"
        self.bin.mkdir()
        sdk = parent / "android-sdk"
        sdk.mkdir()
        files = {"packages/desktop/package.json": '{"name":"desktop-fixture"}\n'}
        if terminal:
            files[TERMINAL] = "export const html = 'original';\n"
        if patch:
            files["scripts/postinstall-patches.mjs"] = 'const patchedPackages = [{ cwd: ".", nodeModulesPath: "node_modules/example", patchPrefix: "example+" }];\n'
            files["patches/example+1.0.0.patch"] = "diff --git a/node_modules/example/value.txt b/node_modules/example/value.txt\n--- a/node_modules/example/value.txt\n+++ b/node_modules/example/value.txt\n@@ -1 +1 @@\n-old\n+new\n"
        seed(self.control, package_json={"version": VERSION}, workspaces=["highlight", "relay", "protocol", "client", "server", "cli", "app"],
             ignore=".dev/\nnode_modules/\npackages/**/dist/\npackages/app/android/\npackages/desktop/release/\npackages/app/dist/\n", files=files, message="test: add product fixture")
        for name, source in (("rw-base", "main"), ("rw-main", "rw-base")):
            git(self.control, "branch", name, source)
        git(self.control, "worktree", "add", self.build, "rw-main")
        if patch:
            write(self.build, "node_modules/example/value.txt", "new\n")
        git(self.control, "switch", "-c", "chore/build-paseo")
        controls = self.control / "dwyanewang"
        write(controls, "package-windows.mjs", 'import {spawnSync} from "node:child_process"; const result=spawnSync("npx",["electron-builder","--config","electron-builder.yml","--win","zip","--x64","--publish","never"],{stdio:"inherit"}); process.exit(result.status);\n')
        copy_controls(controls)
        for directory, roles, extension in ((controls, ["serve-dist", "configure-android-build", "profile-build-resources"], ".sh"), (self.bin, ["paseo", "npx"], "")):
            for role in roles:
                executable(directory / (role + extension), f'#!/usr/bin/env bash\nexec python3 -B {shlex.quote(str(TOOLS))} {role} "$@"\n')
        import shutil
        shutil.copyfile(PROJECT / "dwyanewang/android-native-jobs.gradle", controls / "android-native-jobs.gradle")
        commit(self.control, "test: add build controls", "dwyanewang")
        git(self.control, "branch", "feature/local", "rw-main")
        git(self.control, "worktree", "add", self.feature, "feature/local")
        write(self.feature, "local-feature.txt", "local overlay\n")
        commit(self.feature, "test: add local overlay feature", "local-feature.txt")
        mise_fixture(self.bin / "mise", log_env="PASEO_TEST_COMMAND_LOG", prefix="mise|", install_output="mise tools ready")
        faulting_chmod(self.bin / "chmod", failure_env="PASEO_TEST_FAIL_RESULT_WRITE", pattern="result.env.tmp.", status=6)
        npm_fixture(self.bin / "npm", "artifact")
        directories = ["createBundleReleaseJsAndAssets", "react/release"] if layout == "both" else ["react/release" if layout == "react" else "createBundleReleaseJsAndAssets"]
        self.env = dict(ANDROID_HOME=str(sdk), PASEO_SKIP_TAILSCALE="1", PASEO_TEST_BUILD_ROOT=str(self.build),
                        PASEO_TEST_COMMAND_LOG=str(self.log), PASEO_TEST_BUNDLE_DIRECTORIES=json.dumps(directories), PATH=f"{self.bin}:{os.environ['PATH']}")
        self.script = controls / "build-paseo-artifacts.sh"
        write(self.build, PROTOCOL, "protocol\n")
        main = git(self.control, "rev-parse", "main")
        fields = dict(paseo_preflight_status="ready", rw_base_rebuilt=0, rw_main_rebuilt=rebuilt, dependencies_reinstalled=0,
                      rw_main_after=git(self.build, "rev-parse", "HEAD"), rw_base_after=main, main_after=main, control_head=git(self.control, "rev-parse", "HEAD"))
        write(self.build, self.state, "".join(f"{key}={value}\n" for key, value in fields.items()))
        self.state.chmod(0o600)

    def path(self, relative):
        return self.build / relative

    def commands(self):
        return self.log.read_text() if self.log.exists() else ""

    def field(self, name, value):
        self.state.write_text(re.sub(r"^" + name + "=.*$", name + "=" + value, self.state.read_text(), flags=re.M))

    def execute(self, name, options=None, env=None, status=0):
        options, directory = dict(options or {}), self.build / ".dev" / name
        refs = ["HEAD", "main", "rw-base", "feature/local"]
        before = [git(self.control, "rev-parse", ref) for ref in refs]
        product_head = git(self.build, "rev-parse", "HEAD")
        args = ["--build-root", self.build]
        if not options.get("skip_preflight"):
            args += ["--preflight-state", self.state]
        options["run_dir"] = directory
        result = ok(run(self.control, "bash", self.script, *args, *cli(options), env={**self.env, **(env or {})}), status)
        if (directory / "build.log").exists():
            equals(directory / "exit-status", f"{status}\n")
            absent(directory / "result.env") if status else present(directory / "result.env")
            self.free_lock()
        assert [git(self.control, "rev-parse", ref) for ref in refs] == before
        assert git(self.build, "rev-parse", "HEAD") == product_head
        for root in (self.control, self.build):
            assert git(root, "status", "--porcelain") == ""
        assert git(self.build, "branch", "--show-current") == "rw-main"
        assert git(self.control, "branch", "--list", "rw-local-build-*") == ""
        if self.path(TERMINAL).exists():
            equals(self.path(TERMINAL), "export const html = 'original';\n")
        return SimpleNamespace(stdout=result.stdout, stderr=result.stderr, directory=directory,
                               commands=self.commands(), state=read(directory, "result.env") if (directory / "result.env").exists() else "")

    def free_lock(self):
        ok(run(self.control, "/usr/bin/flock", "-n", self.path(".dev/build-paseo-artifacts.lock"), "true"))


CONTRACTS = [
    ("builds only the Windows artifact while retaining its server prerequisites", dict(target="desktop"), dict(ANDROID_HOME=""), 0,
     [r"PASEO_ARTIFACT_TARGETS=windows", r"PASEO_ARTIFACT_WINDOWS_ZIP="], [r"PASEO_ARTIFACT_APK="],
     [r"serve\|prepare-build --target windows", r"npm\|run build:server", r"profile\|windows-artifacts", r"serve\|--target windows 8800 10800"], [r"expo prebuild --platform android", r"profile\|android-"]),
    ("builds only Android with app dependencies and no Windows or server artifact", dict(target="android", no_serve_dist=True), dict(PASEO_AGENT_ID=""), 0,
     [r"heartbeat status=unavailable", r"PASEO_ARTIFACT_TARGETS=android", r"PASEO_ARTIFACT_APK="], [r"PASEO_ARTIFACT_SERVER=", r"PASEO_ARTIFACT_WINDOWS_ZIP="],
     [r"npm\|run build:app-deps", r"profile\|android-metro-hermes\|\./gradlew :app:createBundleReleaseJsAndAssets --rerun ", r"profile\|android-native-assemble"],
     [r"heartbeat (create|delete)", r"--rerun-tasks", r"^profile\|android-native-assemble\|.*--rerun", r"npm\|run build:server", r"profile\|windows-artifacts", r"paseoNativeJobs|paseo\.native\.jobs|android-native-jobs.gradle"]),
    ("builds only the server and skips app preparation and distribution", dict(target="server"), {}, 0,
     [r"PASEO_ARTIFACT_TARGETS=server", r"PASEO_ARTIFACT_SERVER="], [], [r"npm\|run build:server"], [r"build:terminal-webview", r"serve\|", r"profile\|"]),
    ("rejects ambiguous legacy and current Android bundle outputs before native builds", {}, {}, 1,
     [r"Multiple Android bundles"], [], [], [r"profile\|android-native-assemble|profile\|windows-artifacts"]),
    ("preserves the failing build status and restores terminal-webview", {}, dict(PASEO_TEST_FAIL_LABEL="android-native-assemble"), 7,
     [r"PASEO_ARTIFACT_BUILD_STATUS=failed"], [], [], [r"profile\|windows-artifacts", r"serve\|8800 10800"]),
    ("never starts Windows when the second Android phase reruns the bundle producer", {}, dict(PASEO_BUILD_PARALLEL_MIN_AVAILABLE_BYTES="0", PASEO_TEST_NATIVE_BUNDLE_STATE="EXECUTED"), 1,
     [r"attempted to rerun the bundle producer"], [], [], [r"profile\|windows-artifacts", r"expo export --platform web", r"serve\|8800 10800"]),
    ("supports an explicit clean-checkout build without source synchronization", dict(skip_preflight=True, no_serve_dist=True), {}, 0, [], [], [], [r"serve\|8800 10800"]),
    ("restores rw-main when a local-overlay artifact branch fails", dict(skip_preflight=True, local_branch="feature/local", target="windows", no_serve_dist=True), dict(PASEO_TEST_FAIL_LABEL="windows-artifacts"), 7, [], [], [], []),
]
for name, options, env, status, stdout, no_stdout, commands, no_commands in CONTRACTS:
    def contract(f, options=options, env=env, status=status, stdout=stdout, no_stdout=no_stdout, commands=commands, no_commands=no_commands):
        result = f.execute("contract", options, env, status)
        has(result.stdout, *stdout)
        lacks(result.stdout, *no_stdout)
        has(result.commands, *commands)
        lacks(result.commands, *no_commands)
        if options.get("target") == "android":
            has(read(result.directory, "heartbeat.env"), r"paseo_artifact_heartbeat_status=unavailable")
        if options.get("target") == "server":
            has(result.state, r"paseo_artifact_download_service_started=0")
    case(name, **(dict(layout="both") if "ambiguous" in name else {}))(contract)


@case("builds all targets when the upstream product has removed terminal-webview", terminal=False)
def removed_terminal(f):
    result = f.execute("no-terminal")
    has(result.commands, r"profile\|android-native-assemble", r"profile\|windows-artifacts")
    lacks(result.commands, r"build:terminal-webview")
    absent(f.path(TERMINAL))


@case("verifies the React Native 0.86 release bundle layout", terminal=False, layout="react")
def current_layout(f):
    has(f.execute("react-bundle").commands, r"profile\|android-native-assemble")


@case("native jobs are opt-in and only reach the Android native phase")
def jobs(f):
    result = f.execute("jobs", dict(target="android", android_native_jobs="8", no_serve_dist=True))
    has(result.commands, r"^profile\|android-native-assemble\|.*--max-workers=8 --init-script .*android-native-jobs.gradle -PpaseoNativeJobs=8 ", r"^profile\|android-native-assemble\|.*-Dpaseo\.native\.jobs=8 ")
    lacks(result.commands, r"^profile\|android-metro-hermes\|.*(paseoNativeJobs|init-script)")
    has(result.state, r"paseo_artifact_android_native_jobs=8")


@case("uses a full server rebuild when a rebuilt rw-main has no trusted stamp", rebuilt=1)
def full_rebuild(f):
    result = f.execute("rebuilt")
    has(result.commands, r"npm\|run build:server")
    lacks(result.commands, r"npm\|run build:highlight")
    has(result.state, r"server_build_mode=full")


@case("falls back to profiled serial branches when available memory is below the threshold")
def low_memory(f):
    ordered(f.execute("serial", env=dict(PASEO_BUILD_PARALLEL_MIN_AVAILABLE_BYTES="9000000000000000000")).commands, ["profile|android-native-assemble", "profile|windows-artifacts"])


@case("temporarily merges a local branch without synchronization and restores rw-main")
def local_overlay(f):
    result = f.execute("overlay", dict(skip_preflight=True, local_branch="feature/local", target="windows", no_serve_dist=True))
    ordered(result.commands, ["npm|run format:check", "npm|run lint", "npm|run build --workspace=@getpaseo/relay", "npm|run build:client", "npm|run build:plugin", "npm|run typecheck", "profile|windows-artifacts"])
    absent(f.path("local-feature.txt"))


for name, options, pattern in [
    ("rejects the main daemon port before starting a build", dict(skip_preflight=True, download_port="6767", run_dir="/tmp/paseo-port-check"), r"main daemon port 6767"),
    ("requires skip-preflight for temporary local branches", dict(preflight_state="/does/not/exist", local_branch="feature/local"), r"--local-branch requires --skip-preflight"),
    ("requires an explicit run directory for wait and recovery", dict(skip_preflight=True), r"--run-dir is required"),
]:
    def invalid(_f, options=options, pattern=pattern):
        result = ok(run(PROJECT, "bash", PROJECT / "dwyanewang/build-paseo-artifacts.sh", "--build-root", "/does/not/exist", *cli(options)), 2)
        has(result.stderr, pattern)
    case(name, bare=True)(invalid)


@case("detached launcher prepares the run directory before low-output waiting")
def detached(f):
    directory = f.path(".dev/detached-startup")
    script = '''set -e
source "$1"
paseo_prepare_artifact_run_dir "$2" 5
setsid bash "$3" --build-root "$4" --preflight-state "$5" --target server --no-serve-dist --run-dir "$2" >"$2/launcher.log" 2>&1 < /dev/null &
printf '%s\\n' "$!" >"$2/launcher.pid"
for ((i=0; i<200; i++)); do
  [[ ! -s "$2/pid.env" ]] || break
  sleep 0.01
done
worker_pid=$(sed -n 's/^paseo_artifact_pid=//p' "$2/pid.env")
worker_command=$(sed -n 's/^paseo_artifact_pid_command=//p' "$2/pid.env")
[[ "$worker_command" == build-paseo-artifacts.py ]]
grep -aF -- "$worker_command" "/proc/$worker_pid/cmdline" >/dev/null
[[ "$(paseo_artifact_run_state "$2" || true)" == running ]]
paseo_wait_for_artifact_run "$2" 1 5'''
    ok(run(f.control, "bash", "-c", script, "detached", PROJECT / "dwyanewang/build-paseo-state.sh", directory, f.script, f.build, f.state, env=f.env))
    equals(directory / "exit-status", "0\n")
    present(directory / "pid.env", directory / "launcher.pid")
    has(read(directory, "launch.env"), r"paseo_artifact_launch_status=running", r"paseo_artifact_launch_prepared_at=", r"paseo_artifact_launch_timeout_seconds=5")


@case("builds Android with tracked Expo module diagnostics and package-less local modules")
def tracked_modules(f):
    write(f.build, "packages/app/modules/paseo-valid/package.json", '{"name":"paseo-valid","version":"0.1.0"}\n')
    write(f.build, "packages/app/modules/paseo-local/expo-module.config.json", '{"platforms":["android"]}\n')
    commit(f.build, "test: add tracked Expo modules", "packages/app/modules")
    f.field("rw_main_after", git(f.build, "rev-parse", "HEAD"))
    result = f.execute("tracked-modules", dict(target="android", no_serve_dist=True))
    has(result.stdout, r"Expo module preflight: OK packages/app/modules/paseo-valid", r"Expo module preflight: OK packages/app/modules/paseo-local")
    has(result.state, r"paseo_artifact_build_status=ready", r"paseo_artifact_targets=android")


@case("rejects ignored Expo module remnants before deleting selected artifacts")
def ignored_module(f):
    write(f.build, "packages/app/modules/paseo-word-stream/package.json", '{"name":"paseo-word-stream","version":"0.0.0"}\n')
    file = Path(git(f.build, "rev-parse", "--git-path", "info/exclude"))
    with file.open("a") as output:
        output.write("packages/app/modules/paseo-word-stream/\n")
    old = {"packages/app/android/app/build/outputs/apk/release/app-release.apk": "old apk\n", "packages/desktop/release/Paseo-Setup-old-x64.zip": "old zip\n"}
    for file, content in old.items():
        write(f.build, file, content)
    result = f.execute("ignored-module", dict(target="windows"), dict(ANDROID_HOME=""), 1)
    has(result.stdout + result.stderr, r"rejected untracked/ignored module")
    for file, content in old.items():
        equals(f.path(file), content)
    absent(f.log)


@case("runs the complete three-platform artifact chain from one ready state")
def complete(f):
    result = f.execute("complete", dict(heartbeat_id="fixture-heartbeat"))
    has(result.stdout, r"PASEO_ARTIFACT_BUILD_STATUS=ready", r"PASEO_ARTIFACT_BUILD_VERSION=1\.2\.3-beta\.4")
    ordered(result.commands, ["mise|install", "serve|prepare-build", "npm|run build:terminal-webview", "npm|run build:server", "npx|cross-env APP_VARIANT=production expo prebuild --platform android", "configure|--build-root", "profile|android-metro-hermes", "serve|8800 10800"])
    lacks(result.commands, r"paseo\|heartbeat (create|delete)")
    for command in ["profile|android-native-assemble", "profile|windows-artifacts", "npm|run build --workspace=@getpaseo/expo-two-way-audio", "npx|expo export --platform web", "npm|run build:main --workspace=@getpaseo/desktop", "npx|electron-builder --config electron-builder.yml --win zip --x64 --publish never"]:
        between(result.commands, command)
    has(read(result.directory, "heartbeat.env"), r"paseo_artifact_heartbeat_id=fixture-heartbeat", r"paseo_artifact_heartbeat_cleaned=0")
    has(result.state, r"status=ready", r"paseo_artifact_heartbeat_status=created", r"paseo_artifact_windows_summary=", r"paseo_artifact_parallel_mode=", r"paseo_artifact_android_native_bundle_gate=up-to-date", r"paseo_artifact_parallel_min_available_bytes=17179869184")
    present(result.directory / "windows-artifacts.branch.log")


def request(f, identity, elapsed):
    directory = f.path(".dev/build-paseo-runs/" + identity)
    main = git(f.control, "rev-parse", "main")
    import time
    requested = int(time.time()) - elapsed
    write(directory, "requested-at", f"{requested}\n")
    write(directory, "main.snapshot", f"{main} {requested + 1}\n")
    with f.state.open("a") as output:
        output.write(f"paseo_build_run_id={identity}\npaseo_build_requested_at={requested}\npaseo_build_frozen_at={requested + 1}\n")
    return directory, main


@case("links artifact stages and results to the original request including preflight time")
def linked(f):
    directory, main = request(f, "original-request", 600)
    result = f.execute("linked", dict(target="server"))
    assert re.search(r"^PASEO_BUILD_REQUEST_STAGE_LOG=(.+)$", result.stdout, re.M)[1] == str(directory / "preflight-stages.log")
    assert re.search(r"^PASEO_BUILD_STAGE_LOG=(.+)$", result.stdout, re.M)[1] == str(result.directory / "stages.log")
    has(read(directory, "preflight-stages.log"), r"artifacts:start", r"server:.*build workspace", r"artifacts:end exit=0")
    has(result.state, r"paseo_build_request_id=original-request", "paseo_build_snapshot_main=" + main)
    assert int(re.search(r"^paseo_build_request_total_seconds=(\d+)$", result.state, re.M)[1]) >= 600


@case("reuses a successful attempt for the same request without prepare-build")
def reuse_request(f):
    request(f, "request-recovery", 60)
    f.execute("recovery-first", dict(target="server"))
    f.log.write_text("")
    result = f.execute("recovery-second", dict(target="server"))
    lacks(result.commands, r"build:server|prepare-build")
    absent(result.directory)


def archives(f, versions, dated=False):
    files = []
    for index, version in enumerate(versions):
        file = write(f.build, f"packages/desktop/release/Paseo-Setup-{version}-x64.zip", version + "\n")
        if dated:
            os.utime(file, (1767225600 + index * 86400,) * 2)
        files.append(file)
    return files


@case("keeps only the current and two most recently built Windows zip versions")
def retention(f):
    directory = f.path("packages/desktop/release")
    (directory / "win-unpacked").mkdir(parents=True)
    write(directory, "builder-debug.yml", "debug\n")
    write(directory, "Paseo-Setup-0.7.2-x64.exe", "installer\n")
    archives(f, ["0.5.0-beta.3", "0.5.0-beta.5", "0.5.1", "0.7.0", "0.7.2"], True)
    f.execute("retention", dict(target="windows", no_serve_dist=True), dict(ANDROID_HOME=""))
    assert sorted(file.name for file in directory.glob("Paseo-Setup-*-x64.zip")) == ["Paseo-Setup-0.7.0-x64.zip", "Paseo-Setup-0.7.2-x64.zip", f"Paseo-Setup-{VERSION}-x64.zip"]
    present(*(directory / file for file in ["builder-debug.yml", "Paseo-Setup-0.7.2-x64.exe", "win-unpacked"]))


@case("does not prune Windows zip history before resource validation succeeds")
def failed_retention(f):
    old = archives(f, ["0.5.0", "0.6.0", "0.7.0", "0.8.0"])
    f.execute("bad-retention", dict(target="windows", no_serve_dist=True), dict(ANDROID_HOME="", PASEO_TEST_BAD_SUMMARY_LABEL="windows-artifacts", PASEO_TEST_BAD_SUMMARY_MODE="missing-key"), 1)
    present(*old)


@case("rejects invalid native budgets before preparing artifacts")
def invalid_jobs(f):
    for value in ["", "0", "65", "-1", "1.5", "9999999999999999999999999"]:
        has(f.execute("invalid-jobs", dict(target="android", android_native_jobs=value), status=2).stderr, r"must be in 1..64")
    has(f.execute("wrong-target", dict(target="server", android_native_jobs="8"), status=2).stderr, r"requires the Android target")
    absent(f.log)


def prime(f):
    f.execute("cache-prime", dict(target="server"))
    present(f.stamp)
    f.log.write_text("")


@case("reuses server artifacts only when the trusted stamp still matches")
def trusted(f):
    prime(f)
    result = f.execute("cache-reuse", dict(target="server"))
    lacks(result.commands, r"npm\|run build:server")
    has(result.state, r"paseo_artifact_server_build_mode=trusted-stamp-reuse")


@case("rejects ignored patched-dependency drift before reusing a trusted stamp", patch=True)
def patch_drift(f):
    import shutil
    prime(f)
    shutil.rmtree(f.path("node_modules/example"))
    result = f.execute("patch-drift", dict(target="server"), status=1)
    has(read(result.directory, "build.log"), r"installed package .* is missing: node_modules/example")
    lacks(result.stdout, r"trusted build stamp matched")
    lacks(result.commands, r"serve\|prepare-build")


def changed_source(f, file, content, stamp=False):
    write(f.build, file, content)
    commit(f.build, "change build input", file)
    head = git(f.build, "rev-parse", "HEAD")
    f.field("rw_main_after", head)
    if stamp:
        values = dict(paseo_build_stamp_head=head, paseo_build_stamp_tree=git(f.build, "rev-parse", "HEAD^{tree}"))
        text = f.stamp.read_text()
        for key, value in values.items():
            text = re.sub(r"^" + key + r"=.*$", key + "=" + value, text, flags=re.M)
        f.stamp.write_text(text)


for kind in ["source HEAD", "pinned Node", "dependency lock", "active npm", "missing dist", "damaged dist", "malformed stamp"]:
    def cache_miss(f, kind=kind):
        prime(f)
        if kind == "source HEAD":
            changed_source(f, "source-change.txt", "changed\n")
        elif kind == "pinned Node":
            changed_source(f, ".tool-versions", "nodejs 22.21.0\n", True)
        elif kind == "dependency lock":
            changed_source(f, "package-lock.json", '{"lockfileVersion":3,"changed":true}\n', True)
        elif kind == "active npm":
            file = f.bin / "npm"
            file.write_text(file.read_text().replace("10.9.0", "10.9.1"))
        elif kind == "missing dist":
            f.path(PROTOCOL).unlink()
        elif kind == "damaged dist":
            write(f.build, PROTOCOL, "damaged\n")
        else:
            f.stamp.write_text("paseo_build_stamp_version=$(false)\n")
        f.log.write_text("")
        has(f.execute("cache-rebuild", dict(target="server")).commands, r"npm\|run build:server")
        equals(f.path(PROTOCOL), "protocol\n")
    case("server cache rebuilds after changing " + kind)(cache_miss)


@case("refreshes a changed local-overlay patch before the single dependency install", patch=True)
def changed_patch(f):
    file = f.feature / "patches/example+1.0.0.patch"
    file.write_text(file.read_text().replace("+new\n", "+local\n"))
    commit(f.feature, "test: change local overlay patch", "patches/example+1.0.0.patch")
    result = f.execute("changed-patch", dict(skip_preflight=True, local_branch="feature/local", target="server"))
    assert result.commands.split("\n").count("npm|install") == 1
    assert '"node_modules/example"' in read(result.directory, "local-overlay-patch-refresh.json")
    present(result.directory / "local-overlay-npm-install.log")


@case("verified benchmark overlays retain native caches and still reject patch drift", patch=True)
def inventory(f):
    packages = {"node_modules/example": {"version": "1.0.0"}}
    for file, value in {"package-lock.json": dict(lockfileVersion=3, packages={"": {}, **packages}),
                        "node_modules/.package-lock.json": dict(lockfileVersion=3, packages=packages),
                        "node_modules/example/package.json": dict(name="example", version="1.0.0")}.items():
        write(f.build, file, json.dumps(value))
    write(f.build, "node_modules/example/android/build/object.o", "retain native cache")
    commit(f.build, "test: describe installed inventory", "package-lock.json")
    ok(run(f.build, "node", f.control / "dwyanewang/dependency-install-state.mjs", "record", "--root", f.build, env=f.env))
    file = f.feature / "packages/protocol/package.json"
    manifest = json.loads(file.read_text())
    manifest["scripts"] = {"benchmark:hermes": "node scripts/benchmark-validation-hermes.mjs"}
    file.write_text(json.dumps(manifest))
    commit(f.feature, "test: add audited benchmark", "packages/protocol/package.json")
    options = dict(skip_preflight=True, local_branch="feature/local", target="server")
    lacks(f.execute("native-cache", options).commands, r"^npm\|install$")
    equals(f.path("node_modules/example/android/build/object.o"), "retain native cache")
    write(f.build, "node_modules/example/value.txt", "drift\n")
    result = f.execute("receipt-patch-drift", options, status=1)
    has(result.stdout + result.stderr, r"patch|installed application")
    lacks(result.commands, r"^npm\|install$")


@case("starts Android native and Windows only after Metro and runs them concurrently")
def concurrent(f):
    sync = f.parent / "parallel-sync"
    result = f.execute("parallel", env=dict(PASEO_BUILD_PARALLEL_MIN_AVAILABLE_BYTES="0", PASEO_TEST_PARALLEL_SYNC_DIR=str(sync)))
    present(*(sync / file for file in ["android-native-assemble.started", "android-native-assemble.gate", "windows-artifacts.started"]))
    for branch in ["profile|android-native-assemble", "profile|windows-artifacts"]:
        between(result.commands, branch)
    has(result.state, r"paseo_artifact_parallel_mode=concurrent")


@case("fails fast when another workflow owns the real build-root lock")
def locked(f):
    with held_lock(f.path(".dev/build-paseo-artifacts.lock")):
        result = f.execute("locked", status=1)
        has(result.stderr, r"another build-paseo workflow already owns the build root")
        absent(result.directory, f.log)


@case("terminates and waits for the sibling process group after a parallel branch fails")
def sibling(f):
    started, terminated = f.parent / "native-started", f.parent / "native-terminated"
    result = f.execute("sibling-failed", env=dict(PASEO_BUILD_PARALLEL_MIN_AVAILABLE_BYTES="0", PASEO_TEST_BLOCK_NATIVE="1", PASEO_TEST_FAIL_DELAY_SECONDS="0.2", PASEO_TEST_FAIL_LABEL="windows-artifacts", PASEO_TEST_PARALLEL_SYNC_DIR=str(f.parent / "failure-sync"), PASEO_TEST_NATIVE_BLOCK_STARTED_FILE=str(started), PASEO_TEST_NATIVE_TERMINATED_FILE=str(terminated)), status=7)
    present(started, terminated, result.directory / "android-native-assemble.branch.log", result.directory / "windows-artifacts.branch.log")
    lacks(result.commands, r"serve\|8800 10800")


@case("rejects incomplete or failed resource summaries before distribution", fresh=True)
def summaries(parent):
    for mode, message in [("missing-key", r"resource summary is missing host_cpu_percent"), ("nonzero", r"resource summary recorded a failed command")]:
        with sandbox("paseo-artifacts-summary-") as root:
            result = Fixture(root).execute("bad-summary", env=dict(PASEO_TEST_BAD_SUMMARY_LABEL="windows-artifacts", PASEO_TEST_BAD_SUMMARY_MODE=mode), status=1)
            has(result.stdout, message)
            lacks(result.commands, r"serve\|8800 10800")


@case("the artifact log writer never inherits the build lock")
def writer_lock(f):
    file = f.parent / "tee-fds.log"
    executable(f.bin / "tee", '''#!/usr/bin/env bash
set -euo pipefail
inherited=0
for fd in /proc/$$/fd/*; do
  [[ "$(readlink -- "$fd" 2>/dev/null || true)" != "$PASEO_TEST_BUILD_ROOT/.dev/build-paseo-artifacts.lock" ]] || inherited=1
done
printf '%s\\n' "$inherited" >>"$PASEO_TEST_TEE_FD_LOG"
exec /usr/bin/tee "$@"
''')
    result = f.execute("writer-lock", dict(target="server"), dict(PASEO_TEST_TEE_FD_LOG=str(file)))
    equals(file, "0\n")
    has(read(result.directory, "build.log"), r"PASEO_ARTIFACT_BUILD_STATUS=ready")


@case("a long-lived download process does not inherit the build lock")
def download_lock(f):
    file = f.parent / "download-sleep.pid"
    f.execute("download-lock", env=dict(PASEO_TEST_LONG_LIVED_DOWNLOAD_PID_FILE=str(file)))
    pid = int(file.read_text())
    assert pid > 1
    try:
        f.free_lock()
    finally:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


@case("stops a newly started download service after a late result write failure")
def late_failure(f):
    result = f.execute("result-failed", env=dict(PASEO_TEST_FAIL_RESULT_WRITE="1"), status=6)
    ordered(result.commands, ["serve|8800 10800", "serve|stop"])
    assert not list(result.directory.glob("result.env.tmp.*"))


def stale(f, coordinate, name):
    f.field(coordinate, "0" * 40)
    result = f.execute(name, status=1)
    absent(f.log)
    return result


@case("rejects a stale preflight state before deleting artifacts")
def stale_head(f):
    has(stale(f, "rw_main_after", "stale-head").stdout, r"preflight state is stale")


@case("rejects stale base, main, and control coordinates before deleting artifacts", fresh=True)
def stale_coordinates(_parent):
    for coordinate, label in [("rw_base_after", "rw-base"), ("main_after", "main"), ("control_head", "control")]:
        with sandbox("paseo-artifacts-coordinate-") as root:
            has(stale(Fixture(root), coordinate, "stale-coordinate").stdout, f"preflight state is stale: {label} expected")


if __name__ == "__main__":
    if sys.argv[1] == "--list":
        print(json.dumps(list(CASES)))
    else:
        action, configuration = CASES[sys.argv[1]]
        with sandbox("paseo-artifact-contract-") as parent:
            bare = configuration.pop("bare", False) or configuration.pop("fresh", False)
            action(parent if bare else Fixture(parent, **configuration))
