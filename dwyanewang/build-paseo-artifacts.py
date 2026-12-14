#!/usr/bin/env python3
"""Build selected artifacts while owning the worktree lock and child sessions."""
import fcntl
import json
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import sys
import time
from types import SimpleNamespace
from lifecycle import (ControlError as BuildError, need, read_state,
                       write_state as persist_state, same_repository, worktree_for)

TOOLS = Path(__file__).resolve().parent
TERMINAL = "packages/app/src/terminal/webview/terminal-emulator-webview-html.ts"
TASK = "> Task :app:createBundleReleaseJsAndAssets"
GATE = TASK + " UP-TO-DATE"
SUMMARY_KEYS = "exit_status systemd_cleanup_degraded command_wall_seconds average_cpu_cores host_cpu_percent peak_sampled_cpu_cores memory_peak_bytes swap_peak_bytes minimum_host_mem_available_bytes".split()
build = None


def options(args):
    values = {"--build-root": "root", "--preflight-state": "state", "--run-dir": "run_dir",
              "--heartbeat-id": "heartbeat", "--android-native-jobs": "jobs",
              "--download-port": "port", "--download-ttl": "ttl"}
    opt = dict(branches=[], targets=set(), port="8800", ttl="10800", serve=True,
               minimum=os.environ.get("PASEO_BUILD_PARALLEL_MIN_AVAILABLE_BYTES", "17179869184"))
    while args:
        flag = args.pop(0)
        if flag in ("--help", "-h"):
            print("Usage: bash dwyanewang/build-paseo-artifacts.sh --build-root PATH "
                  "(--preflight-state PATH | --skip-preflight) --run-dir PATH\n" +
                  "\n".join(values) + "\n--local-branch BRANCH\n--target server|android|windows|desktop\n--no-serve-dist")
            return None
        if flag in ("--skip-preflight", "--no-serve-dist"):
            opt["skip" if flag == "--skip-preflight" else "serve"] = flag == "--skip-preflight"
            continue
        need(flag in values or flag in ("--local-branch", "--target"), f"Unknown argument: {flag}", 2)
        need(args, f"missing value for {flag}", 2)
        value = args.pop(0)
        if flag == "--local-branch":
            opt["branches"].append(value)
        elif flag == "--target":
            need(value in ("all", "server", "android", "windows", "desktop"), f"unknown build target: {value}", 2)
            opt["targets"].update(("server", "android", "windows") if value == "all" else ("windows" if value == "desktop" else value,))
        else:
            key = values[flag]
            need(key in ("port", "ttl") or key not in opt, f"{flag} may only be specified once", 2)
            opt[key] = value
    need(opt.get("root"), "--build-root is required", 2)
    need(not (opt.get("state") and opt.get("skip")), "--preflight-state and --skip-preflight are mutually exclusive", 2)
    need(opt.get("state") or opt.get("skip"), "exactly one of --preflight-state and --skip-preflight is required", 2)
    need(not opt["branches"] or opt.get("skip"), "--local-branch requires --skip-preflight", 2)
    need(opt.get("run_dir"), "--run-dir is required; choose an absolute attempt directory before starting the build", 2)
    opt["targets"] = [target for target in ("server", "android", "windows") if target in (opt["targets"] or {"server", "android", "windows"})]
    if "jobs" in opt:
        need(re.fullmatch(r"[1-9][0-9]?", opt["jobs"]) and int(opt["jobs"]) <= 64, "--android-native-jobs must be in 1..64", 2)
        need("android" in opt["targets"], "--android-native-jobs requires the Android target", 2)
    for key, label, maximum in (("port", "download port", 65535), ("ttl", "download TTL", 604800)):
        need(re.fullmatch(r"[0-9]+", opt[key]), f"{label} must be numeric: {opt[key]}", 2)
        opt[key] = int(opt[key])
        need(1 <= opt[key] <= maximum, f"{label} must be in 1..{maximum}: {opt[key]}", 2)
    need(opt["port"] != 6767, "refusing to use the main daemon port 6767", 2)
    need(re.fullmatch(r"[0-9]+", opt["minimum"]), "parallel minimum available memory must be numeric", 2)
    opt["minimum"] = int(opt["minimum"])
    opt["serve"] &= any(target != "server" for target in opt["targets"])
    return SimpleNamespace(**opt)


def command(args, cwd=None, data=None, allow=False):
    result = subprocess.run([str(arg) for arg in args], cwd=cwd, input=data, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, close_fds=True)
    need(allow or result.returncode == 0, result.stderr.strip() or f"{args[0]} failed", exit_code(result.returncode))
    return result


def git(root, *args, check=False):
    result = command(["git", "-C", root, *args], allow=check)
    return result.returncode == 0 if check else result.stdout.strip()


def bridge(action, file="", data=None, allow=False):
    result = command(["node", TOOLS / "build-paseo-artifacts.mjs", action, file],
                     cwd=build.root, data=None if data is None else json.dumps(data, default=str), allow=allow)
    if allow:
        return result
    if action == "modules":
        # Expo validation emits diagnostic lines rather than a JSON result.
        if result.stdout:
            emit(result.stdout)
        return None
    return json.loads(result.stdout) if result.stdout.strip() else None


def write_state(file, fields, prefix="paseo_artifact_"):
    persist_state(file, {prefix + key: value for key, value in fields.items()})


def raw_state(file):
    if not file.is_file():
        return {}
    return dict(line.split("=", 1) for line in file.read_bytes().decode().split("\n") if "=" in line)


def nonempty(file):
    return file.is_file() and file.stat().st_size > 0


def clean(root, message=None):
    need(not git(root, "status", "--porcelain"), message or f"worktree is not clean: {root}")


def emit(value):
    data = value if isinstance(value, bytes) else str(value).encode()
    for file in (getattr(build, "log", None), getattr(build, "install_log", None)):
        if file:
            with file.open("ab") as output:
                output.write(data)
    stream = build.tee.stdin if build and hasattr(build, "tee") else sys.stdout.buffer
    try:
        stream.write(data)
        stream.flush()
    except (BrokenPipeError, OSError):
        pass  # Presentation may disconnect; authoritative state and log still advance.


def line(value):
    emit(str(value) + "\n")


def stage(value):
    message = f"[{time.strftime('%Y-%m-%d %H:%M:%S %z')}] {value}"
    line(message)
    with build.stages.open("a") as output:
        output.write(message + "\n")
    if build.request.get("stage_log"):
        with build.request["stage_log"].open("a") as output:
            output.write(message + f" artifact-attempt={build.run_id}\n")


def exit_code(code):
    return 128 - code if code < 0 else code


def run(args, cwd=None, env=None, file=None, grace=False):
    output = file.open("wb") if file else subprocess.PIPE
    child = subprocess.Popen([str(arg) for arg in args], cwd=cwd or build.root,
                             env={**os.environ, **(env or {})}, stdin=subprocess.DEVNULL,
                             stdout=output, stderr=subprocess.STDOUT, close_fds=True, start_new_session=True)
    if file:
        output.close()
    record = SimpleNamespace(child=child, file=file, pid=child.pid)
    build.children.append(record)
    if file:
        return record
    # Drain without waiting on pipe descriptors held by a detached download service.
    while True:
        ready, _, _ = select.select([child.stdout], [], [], 0.1)
        if ready:
            chunk = os.read(child.stdout.fileno(), 65536)
            if not chunk:
                break
            emit(chunk)
        if grace and child.poll() is not None and not ready:
            break
    status = exit_code(child.wait())
    child.stdout.close()
    build.children.remove(record)
    need(status == 0, f"{args[0]} exited with status {status}", status)
    return record


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def terminate(pid):
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass


def stop(record):
    terminate(record.pid)
    for _ in range(30):
        record.child.poll()
        if not alive(record.pid):
            break
        time.sleep(0.1)
    # Let the profiler clean its cgroup first, then signal only our own session.
    terminate(-record.pid)
    for _ in range(10):
        record.child.poll()
        if not alive(-record.pid):
            break
        time.sleep(0.1)
    if alive(-record.pid):
        line(f"build-paseo-artifacts: process group {record.pid} did not exit after SIGTERM; leaving it for safe external cleanup.")
    if record.child.poll() is not None and record in build.children:
        build.children.remove(record)


def initialize(opt):
    global build
    control = Path(git(TOOLS, "rev-parse", "--show-toplevel")).resolve()
    helpers = {"patched": ("PASEO_PATCHED_DEPENDENCIES_HELPER", "prepare-patched-dependencies.mjs"),
               "installed": ("PASEO_DEPENDENCY_INSTALL_STATE_HELPER", "dependency-install-state.mjs"),
               "router": ("PASEO_EXPO_ROUTER_TYPES_HELPER", "refresh-expo-router-types.mjs")}
    helpers = {key: os.environ.get(variable, str(TOOLS / name)) for key, (variable, name) in helpers.items()}
    for key in ("patched", "router"):
        need(Path(helpers[key]).is_file(), f"missing {key} dependencies helper: {helpers[key]}")
    if getattr(opt, "jobs", None):
        need((TOOLS / "android-native-jobs.gradle").is_file(), "missing Android native jobs init script")
    need(Path(opt.root).is_dir(), f"build root is not a directory: {opt.root}")
    root = Path(opt.root).resolve()
    need(root == Path(git(root, "rev-parse", "--show-toplevel")).resolve(), "--build-root must name the worktree root")
    need(root != control, "control and build worktrees must be distinct")
    same_repository(control, root)
    (root / ".dev").mkdir(exist_ok=True)
    lock = (root / ".dev/build-paseo-artifacts.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        raise BuildError(f"another build-paseo workflow already owns the build root: {root}")
    build = SimpleNamespace(opt=opt, root=root, control=control, lock=lock, children=[], request={},
                            outputs={}, summaries={}, mode="skipped", started=int(time.time()),
                            parallel="not-applicable", gate="not-selected", memory=0, archives=0,
                            pruned=0, overlay=None, restore_terminal=False, download_cleanup=False, **helpers)
    need(git(control, "symbolic-ref", "--quiet", "--short", "HEAD") == "chore/build-paseo", "control worktree must be on chore/build-paseo")
    clean(control)
    clean(root)
    build.branch = build.base_branch = git(root, "symbolic-ref", "--quiet", "--short", "HEAD")
    build.head = build.base_head = git(root, "rev-parse", "HEAD")
    build.control_head = git(control, "rev-parse", "HEAD")
    build.branch_heads = []
    need(not opt.branches or build.branch == "rw-main", "local overlay builds must start from rw-main")
    seen = set()
    for name in opt.branches:
        need(git(root, "check-ref-format", "--branch", name, check=True), f"invalid local branch: {name}")
        need(name not in ("main", "rw-base", "rw-main", "chore/build-paseo"), f"local overlay uses a reserved branch: {name}")
        need(name not in seen, f"duplicate --local-branch value: {name}", 2)
        seen.add(name)
        need(git(root, "show-ref", "--verify", "--quiet", f"refs/heads/{name}", check=True), f"local overlay branch does not exist: {name}")
        location = worktree_for(control, name)
        if location:
            clean(location, f"worktree for local overlay branch is dirty: {location}")
        build.branch_heads.append(git(root, "rev-parse", name))
    build.run_dir = Path(command(["realpath", "-m", "--", opt.run_dir], cwd=control).stdout.strip())
    if getattr(opt, "state", None):
        request = raw_state(Path(opt.state)).get("paseo_build_run_id", "")
        if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}", request):
            for result in (root / ".dev").rglob("result.env"):
                fields = raw_state(result)
                if (fields.get("paseo_artifact_build_status") == "ready" and fields.get("paseo_build_request_id") == request
                        and fields.get("paseo_artifact_build_run_dir") == str(result.parent)
                        and (result.parent / "exit-status").is_file() and (result.parent / "exit-status").read_text().strip() == "0"):
                    line(f"build-paseo-artifacts: request {request} already has a successful attempt; read-only reuse: {result.parent}\nPASEO_ARTIFACT_BUILD_STATUS=ready\nPASEO_BUILD_RUN_DIR={result.parent}")
                    return False
    launch = build.run_dir / "launch.env"
    need(not build.run_dir.exists() or launch.exists(), f"run directory already exists: {build.run_dir}")
    build.run_dir.mkdir(parents=True, exist_ok=True)
    if launch.exists():
        fields = read_state(launch)
        need(fields.get("paseo_artifact_launch_status") == "starting", "run directory launch marker is not starting", 2)
        for key in ("paseo_artifact_launch_prepared_at", "paseo_artifact_launch_timeout_seconds"):
            need(re.fullmatch(r"[0-9]+", fields.get(key, "")), "run directory launch marker is incomplete", 2)
        fields.update(paseo_artifact_launch_status="running", paseo_artifact_launch_started_at=int(time.time()))
        write_state(launch, fields, "")
    build.run_id = time.strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}"
    build.log, build.stages = (build.run_dir / name for name in ("build.log", "stages.log"))
    build.log.write_text("")
    build.stages.write_text("")
    build.tee = subprocess.Popen(["tee"], stdin=subprocess.PIPE, close_fds=True)
    write_state(build.run_dir / "pid.env", dict(pid=os.getpid(), pid_start_ticks=bridge("pid", str(os.getpid())), pid_command="build-paseo-artifacts.py"))
    line(f"PASEO_BUILD_RUN_DIR={build.run_dir}\nPASEO_BUILD_LOG={build.log}\nPASEO_BUILD_STAGE_LOG={build.stages}")
    return True


def preflight():
    if not getattr(build.opt, "state", None):
        return
    need(Path(build.opt.state).is_file(), f"preflight state does not exist: {build.opt.state}")
    fields = read_state(build.opt.state)
    need(fields.get("paseo_preflight_status") == "ready", "preflight state is not ready")
    for key in ("rw_main_rebuilt", "rw_base_rebuilt", "dependencies_reinstalled"):
        need(fields.get(key) in ("0", "1"), f"invalid {key} value in preflight state")
    need(build.branch == "rw-main", "ready builds must use rw-main")
    for key, root, ref, label in (("rw_main_after", build.root, "HEAD", ""), ("rw_base_after", build.control, "refs/heads/rw-base", "rw-base "),
                                   ("main_after", build.control, "refs/heads/main", "main "), ("control_head", build.control, "HEAD", "control ")):
        need(re.fullmatch(r"[0-9a-f]{40}", fields.get(key, "")), f"invalid {key} value in preflight state")
        current = git(root, "rev-parse", ref)
        need(current == fields[key], f"preflight state is stale: {label}expected {fields[key]}, current {current}")
    build.ready = fields
    build.mode = "ready-state"
    if fields.get("paseo_build_run_id"):
        identity = fields["paseo_build_run_id"]
        need(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}", identity), "invalid request run id")
        for key in ("paseo_build_requested_at", "paseo_build_frozen_at"):
            need(re.fullmatch(r"[1-9][0-9]{0,9}", fields.get(key, "")), "invalid request timestamps")
        directory = build.root / ".dev/build-paseo-runs" / identity
        need(directory.is_dir() and not directory.is_symlink(), "request log directory is missing or a symlink")
        need((directory / "requested-at").read_text().strip() == fields["paseo_build_requested_at"], "request start time changed")
        need((directory / "main.snapshot").read_text().strip() == fields["main_after"] + " " + fields["paseo_build_frozen_at"], "request snapshot changed; rerun preflight")
        started, frozen = (int(fields[key]) for key in ("paseo_build_requested_at", "paseo_build_frozen_at"))
        need(started <= frozen <= build.started, "invalid request time ordering")
        build.request = dict(id=identity, directory=directory, started=started, frozen=frozen, stage_log=directory / "preflight-stages.log")
        stage(f"artifacts:start log={build.log} result={build.run_dir / 'result.env'}")
        line(f"PASEO_BUILD_REQUEST_DIR={directory}\nPASEO_BUILD_SNAPSHOT_MAIN={fields['main_after']}\nPASEO_BUILD_FROZEN_AT={frozen}\nPASEO_BUILD_REQUEST_STAGE_LOG={build.request['stage_log']}")


def prepare_environment():
    supplied = os.environ.get("PASEO_ARTIFACT_HEARTBEAT_ID", "")
    explicit = getattr(build.opt, "heartbeat", "")
    need(not explicit or not supplied or explicit == supplied, "heartbeat ID supplied by --heartbeat-id and PASEO_ARTIFACT_HEARTBEAT_ID disagree", 2)
    build.heartbeat_id = explicit or supplied
    need(not re.search(r"[\r\n]", build.heartbeat_id), "heartbeat ID must not contain a newline", 2)
    build.heartbeat_status = "created" if build.heartbeat_id else "unavailable"
    fields = dict(heartbeat_id=build.heartbeat_id, heartbeat_status=build.heartbeat_status, heartbeat_cleaned=0)
    if build.heartbeat_id:
        fields["heartbeat_cleanup_owner"] = os.environ.get("PASEO_AGENT_ID", "unknown")
    write_state(build.run_dir / "heartbeat.env", fields)
    line(f"build-paseo: heartbeat status={build.heartbeat_status}; cleanup is delegated to the owning agent through MCP.")
    stage("environment: activate repository-pinned mise toolchain")
    run(["mise", "install"])
    environment = command(["bash", "-c", 'eval "$(mise activate bash)"; env -0'], cwd=build.root).stdout
    os.environ.update(record.split("=", 1) for record in environment.split("\0") if record)
    if "android" in build.opt.targets:
        need(os.environ.get("ANDROID_HOME"), "ANDROID_HOME was not set by the repository mise config")
        os.environ["ANDROID_SDK_ROOT"] = os.environ["ANDROID_HOME"]
    os.environ["WINEPREFIX"] = os.environ.get("PASEO_WINEPREFIX", str(Path.home() / ".local/share/paseo/wineprefix"))
    os.environ["PASEO_BUILD_ROOT"] = str(build.root)


def patch(action, *args):
    run(["node", build.patched, action, "--root", build.root, *args])


def local_overlay():
    if not build.opt.branches:
        return
    build.overlay = "rw-local-build-" + build.run_id
    stage(f"local-overlay: create {build.overlay} from {build.base_branch} {build.base_head}")
    git(build.root, "switch", "--quiet", "--create", build.overlay, build.base_head)
    for name, head in zip(build.opt.branches, build.branch_heads):
        need(git(build.root, "rev-parse", name) == head, f"local overlay branch moved before merge: {name}")
        stage(f"local-overlay: merge {name} at {head}")
        run(["git", "merge", "--no-ff", "--no-edit", head], env={"GIT_MERGE_AUTOEDIT": "no"})
    receipt = command(["node", build.installed, "check", "--root", build.root], cwd=build.root, allow=True)
    if receipt.returncode == 0:
        patch("validate")
        patch("verify")
        stage("local-overlay: reuse verified dependency installation")
    else:
        need(receipt.returncode == 3, "dependency installation check failed", exit_code(receipt.returncode))
        state = build.run_dir / "local-overlay-patch-refresh.json"
        stage("local-overlay: install dependencies for unverified or changed installation inputs")
        run(["node", build.installed, "invalidate", "--root", build.root])
        patch("prepare", "--old-ref", build.base_head, "--new-ref", "HEAD", "--state-file", state)
        build.install_log = build.run_dir / "local-overlay-npm-install.log"
        build.install_log.write_text("")
        try:
            run(["npm", "install"])
        finally:
            log = build.install_log
            build.install_log = None
        run(["node", build.patched, "check-install-log", "--log", log])
        patch("verify", "--state-file", state)
        patch("restore-reordered-lockfile")
        clean(build.root, "local overlay dependency installation left checkout changes")
        if command(["node", build.installed, "record", "--root", build.root], cwd=build.root, allow=True).returncode:
            line("dependency-install: no reusable receipt; a future build will reinstall.")
    clean(build.root, "local overlay dependency preparation left tracked or untracked changes")
    stage("local-overlay: run format and lint before builds")
    for script in ("format:check", "lint"):
        run(["npm", "run", script])
    stage("local-overlay: refresh generated workspace declarations")
    run(["node", build.router, "--root", build.root])
    for args in (("build", "--workspace=@getpaseo/relay"), ("build:client",), ("build:plugin",), ("typecheck",)):
        run(["npm", "run", *args])
    clean(build.root, "local overlay readiness checks left tracked or untracked changes")
    build.head, build.branch, build.mode = git(build.root, "rev-parse", "HEAD"), build.overlay, "local-overlay"
    stage(f"local-overlay: candidate ready at {build.head}")


def prepare_artifacts():
    if not build.opt.branches:
        stage("dependencies: validate patch registry and installed applications")
        patch("validate")
        patch("verify")
    else:
        stage("dependencies: patch registry and installed applications verified during local-overlay preparation")
    build.version = json.loads((build.root / "package.json").read_text()).get("version")
    need(isinstance(build.version, str) and re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z.+-]*", build.version), "could not read a safe package version")
    build.has_terminal = git(build.root, "ls-files", "--error-unmatch", "--", TERMINAL, check=True)
    selected = [target for target in build.opt.targets if target != "server"]
    build.serve_args = [] if len(selected) == 2 else [arg for target in selected for arg in ("--target", target)]
    build.profile = build.root / ".dev/build-profiles" / build.run_id if selected else None
    if selected:
        stage(f"prepare-build: clear exact selected artifacts and write this run's marker ({','.join(build.opt.targets)})")
        run(["bash", TOOLS / "serve-dist.sh", "prepare-build", *build.serve_args])
        if build.has_terminal:
            build.restore_terminal = True
            stage("terminal-webview: regenerate embedded HTML")
            run(["npm", "run", "build:terminal-webview"], cwd=build.root / "packages/app")
        else:
            stage("terminal-webview: removed from the product tree; no generated HTML to prepare")
    else:
        stage("prepare-build: server-only selection has no downloadable artifact marker")
    if "server" in build.opt.targets or "windows" in build.opt.targets:
        stage("server: build workspace artifacts required by selected targets")
        stamp = build.root / ".dev/build-paseo-server-build.env"
        verified = bridge("verify-stamp", data=dict(root=build.root, file=stamp, identity="exact-head", required="server-build"))
        if verified["matched"]:
            build.server_mode = "trusted-stamp-reuse"
            stage("server: trusted build stamp matched; reuse workspace artifacts")
        else:
            stage(f"server: trusted build stamp missed ({verified['reason']}); rebuild workspace artifacts")
            stamp.unlink(missing_ok=True)
            run(["npm", "run", "build:server"])
            build.server_mode = "full"
            if bridge("write-stamp", data=dict(root=build.root, file=stamp, level="server-build"), allow=True).returncode:
                stamp.unlink(missing_ok=True)
                line("build-paseo-artifacts: could not record the optional server build stamp; future builds will rebuild.")
        for label, relative in (("server", "packages/server/dist/server/server/exports.js"), ("CLI", "packages/cli/dist/index.js")):
            file = build.root / relative
            need(nonempty(file), f"{label} entry artifact is missing or empty: {file}")
            if label == "server" and "server" in build.opt.targets:
                build.outputs["server"] = file
        stage("server: CLI, server, and protocol artifacts verified")
    else:
        stage("android: build app workspace dependencies")
        run(["npm", "run", "build:app-deps"])
        build.server_mode = "app-deps-only"
    need(any((build.root / "packages/protocol/dist").glob("*.js")), "protocol JavaScript artifacts are missing")


def profiled(label, args, cwd=None, background=False):
    file = build.run_dir / f"{label}.branch.log" if background else None
    if file:
        line(f"PASEO_PARALLEL_BRANCH_LOG={label}|{file}")
    record = run(["bash", TOOLS / "profile-build-resources.sh", "--label", label, "--output-dir", build.profile, "--", *args], cwd=cwd, file=file)
    record.label = label
    return record


def android_bundle():
    if "android" not in build.opt.targets:
        return
    app = build.root / "packages/app"
    stage("android: Expo prebuild")
    run(["npx", "cross-env", "APP_VARIANT=production", "expo", "prebuild", "--platform", "android"], cwd=app, env={"CI": "1"})
    stage("android: configure Metro 8 workers and local-balanced Hermes")
    run(["bash", TOOLS / "configure-android-build.sh", "--build-root", build.root, "--metro-workers", "8", "--hermes-profile", "local-balanced"])
    stage(f"android: Metro/Hermes first phase (profile: {build.profile})")
    # Only rerun the bundle producer: RN omits sibling workspace dist inputs.
    profiled("android-metro-hermes", ["./gradlew", ":app:createBundleReleaseJsAndAssets", "--rerun", "--no-daemon", "--no-parallel", "--max-workers=1", "-Dorg.gradle.jvmargs=-Xmx2g -XX:MaxMetaspaceSize=768m", "-PreactNativeArchitectures=arm64-v8a"], app / "android")
    bundles = [app / "android/app/build/generated/assets" / name / "index.android.bundle" for name in ("createBundleReleaseJsAndAssets", "react/release")]
    bundles = [file for file in bundles if nonempty(file)]
    need(bundles, "Android bundle is missing or empty in the supported React Native output directories")
    need(len(bundles) == 1, "Multiple Android bundles found; cannot identify the current release output")
    stage(f"android: bundle verified ({bundles[0]})")


def bundle_gate(record):
    while True:
        observed = next((value for value in record.file.read_bytes().decode().split("\n") if value == TASK or value.startswith(TASK + " ")), None)
        if observed == GATE:
            build.gate = "up-to-date"
            stage("android: second-phase bundle producer is UP-TO-DATE; Windows may start")
            return
        if observed:
            build.gate = "not-up-to-date"
            stop(record)
            raise BuildError(f"second Android phase attempted to rerun the bundle producer: {observed}")
        status = record.child.poll()
        if status is not None:
            build.gate = "native-failed-before-gate" if status else "missing"
            need(status == 0, f"native branch failed before the bundle producer gate (status {exit_code(status)})", exit_code(status))
            raise BuildError("Android native branch completed without an UP-TO-DATE bundle producer gate")
        time.sleep(0.05)


def wait_branches():
    while build.children:
        for record in list(build.children):
            status = record.child.poll()
            if status is None:
                continue
            build.children.remove(record)
            stage(f"parallel: {record.label} exited with status {exit_code(status)}")
            if status:
                for sibling in list(build.children):
                    stop(sibling)
                raise BuildError(f"parallel branch failed: {record.label} (status {exit_code(status)})", exit_code(status))
        time.sleep(0.05)


def artifact_branches():
    if not build.profile:
        return
    os.environ.update(PYTHONPATH="", PYTHONHOME="", WINEDEBUG="-all", CI="1")
    android, windows = (target in build.opt.targets for target in ("android", "windows"))
    try:
        if android:
            jobs = getattr(build.opt, "jobs", None)
            args = ["--init-script", TOOLS / "android-native-jobs.gradle", f"-PpaseoNativeJobs={jobs}", f"-Dpaseo.native.jobs={jobs}"] if jobs else []
            native = profiled("android-native-assemble", ["./gradlew", "assembleRelease", "--console=plain", "--no-daemon", "--parallel", "--max-workers=8", *args, "-Dorg.gradle.jvmargs=-Xmx4g -XX:MaxMetaspaceSize=1024m", "-PreactNativeArchitectures=arm64-v8a"], build.root / "packages/app/android", True)
            bundle_gate(native)
        if android and windows:
            memory = re.search(r"^MemAvailable:\s+(\d+)", Path("/proc/meminfo").read_text(), re.M)
            need(memory, "could not read MemAvailable from /proc/meminfo")
            build.memory = int(memory[1]) * 1024
            build.parallel = "concurrent" if build.memory >= build.opt.minimum else "serial-low-memory"
            stage(f"artifact branches: {'concurrent mode' if build.parallel == 'concurrent' else 'serial low-memory fallback'} after bundle gate (MemAvailable={build.memory}, minimum={build.opt.minimum})")
            if build.parallel == "serial-low-memory":
                wait_branches()
        else:
            build.parallel = "android-only" if android else "windows-only"
        if windows:
            script = '''set -Eeuo pipefail
cd "$1"
npm run build --workspace=@getpaseo/expo-two-way-audio
(cd packages/app && PASEO_WEB_PLATFORM=electron npx expo export --platform web)
npm run build:main --workspace=@getpaseo/desktop
(cd packages/desktop && ELECTRON_BUILDER_COMPRESSION_LEVEL=3 node "$2" "$1")'''
            profiled("windows-artifacts", ["bash", "-c", script, "paseo-windows", build.root, TOOLS / "package-windows.mjs"], background=True)
        wait_branches()
    finally:
        stage("artifact branches: replay isolated logs")
        for selected, label in ((android, "android-native-assemble"), (windows, "windows-artifacts")):
            if selected:
                file = build.run_dir / f"{label}.branch.log"
                line(f"PASEO_PARALLEL_BRANCH_LOG_BEGIN={label}|{file}")
                emit(file.read_bytes() if file.exists() else f"build-paseo-artifacts: branch log is missing: {file}\n")
                line(f"PASEO_PARALLEL_BRANCH_LOG_END={label}|{file}")


def restore_overlay():
    if not build.overlay:
        return
    if git(build.root, "rev-parse", "--quiet", "--verify", "MERGE_HEAD", check=True):
        git(build.root, "merge", "--abort")
    current = git(build.root, "symbolic-ref", "--quiet", "--short", "HEAD")
    need(current in (build.overlay, build.base_branch), f"local overlay cleanup found unexpected branch: {current}")
    if current == build.overlay:
        git(build.root, "switch", "--quiet", build.base_branch)
    if git(build.root, "show-ref", "--verify", "--quiet", f"refs/heads/{build.overlay}", check=True):
        git(build.root, "branch", "-D", build.overlay)
    build.overlay = None


def restore_terminal():
    if build.restore_terminal:
        git(build.root, "restore", "--worktree", "--", TERMINAL)
        build.restore_terminal = False


def verify_artifacts():
    if "android" in build.opt.targets:
        transcript = build.profile / "android-native-assemble.transcript.log"
        need(GATE in transcript.read_bytes().decode().split("\n"), f"second Android phase did not keep the bundle producer UP-TO-DATE: {transcript}")
        build.outputs["apk"] = build.root / "packages/app/android/app/build/outputs/apk/release/app-release.apk"
    if "windows" in build.opt.targets:
        build.outputs["windows_zip"] = build.root / f"packages/desktop/release/Paseo-Setup-{build.version}-x64.zip"
    for label, file in build.outputs.items():
        need(nonempty(file), f"{label} artifact is missing or empty: {file}")
    restore_terminal()
    stage("cleanup: terminal-webview restored" if build.has_terminal else "cleanup: product tree has no terminal-webview generated file")
    for root, head, label in ((build.root, build.head, "build"), (build.control, build.control_head, "control")):
        clean(root, f"{label} worktree changed during artifact generation: {root}")
        need(git(root, "rev-parse", "HEAD") == head, f"{label} HEAD changed during artifact generation")
    for name, head in zip(build.opt.branches, build.branch_heads):
        need(git(build.root, "rev-parse", name) == head, f"local overlay branch moved during artifact generation: {name}")
    if hasattr(build, "ready"):
        for name, key in (("main", "main_after"), ("rw-base", "rw_base_after")):
            need(git(build.control, "rev-parse", f"refs/heads/{name}") == build.ready[key], f"{name} moved during artifact generation; rerun preflight")
    if build.overlay:
        restore_overlay()
        stage(f"local-overlay: restored {build.base_branch} and removed the temporary candidate")
        need(git(build.root, "rev-parse", "HEAD") == build.base_head, f"{build.base_branch} moved during the local overlay build")
        clean(build.root)
    labels = (["android-metro-hermes", "android-native-assemble"] if "android" in build.opt.targets else []) + (["windows-artifacts"] if "windows" in build.opt.targets else [])
    for label in labels:
        file = build.profile / f"{label}.summary"
        need(nonempty(file), f"resource summary is missing or empty: {file}")
        fields = raw_state(file)
        for key in SUMMARY_KEYS:
            need(key in fields, f"resource summary is missing {key}: {file}")
        need(fields["exit_status"] == "0", f"resource summary recorded a failed command: {file}")
        build.summaries[label] = file
        platform = "WINDOWS" if label.startswith("windows") else "ANDROID"
        line(f"PASEO_{platform}_SUMMARY_BEGIN={file}\n" + "\n".join(f"{key}={fields[key]}" for key in SUMMARY_KEYS) + f"\nPASEO_{platform}_SUMMARY_END={file}")
    emit(command(["stat", "--printf=PASEO_ARTIFACT_STAT=%n|%s|%y\n", *build.outputs.values()], cwd=build.root).stdout)
    if "windows_zip" in build.outputs:
        current = build.outputs["windows_zip"]
        archives = [file for file in current.parent.iterdir() if file.is_file() and re.fullmatch(r"Paseo-Setup-[0-9A-Za-z][0-9A-Za-z.+-]*-x64\.zip", file.name) and file != current]
        archives.sort(key=lambda file: (file.stat().st_mtime_ns, str(file)), reverse=True)
        build.archives = 1 + min(2, len(archives))
        for file in archives[2:]:
            file.unlink()
            build.pruned += 1
            line(f"PASEO_ARTIFACT_WINDOWS_PRUNED={file}")
        stage(f"windows: retained {build.archives} newest x64 zip archive(s), pruned {build.pruned} older archive(s)")


def result():
    finished = int(time.time())
    android, windows = (target in build.opt.targets for target in ("android", "windows"))
    fields = dict(build_status="ready", build_version=build.version, build_root=build.root,
                  build_run_dir=build.run_dir, build_log=build.log, stage_log=build.stages,
                  exit_status_file=build.run_dir / "exit-status", heartbeat_status=build.heartbeat_status,
                  heartbeat_id=build.heartbeat_id, total_seconds=finished - build.started,
                  targets=",".join(build.opt.targets), preflight_mode=build.mode, server_build_mode=build.server_mode,
                  server="", apk="", windows_zip="", windows_retention_limit=3,
                  windows_archive_count=build.archives, windows_pruned_count=build.pruned,
                  android_profile_dir=build.profile if android else "", windows_profile_dir=build.profile if windows else "",
                  android_metro_summary=build.summaries.get("android-metro-hermes", ""), android_native_summary=build.summaries.get("android-native-assemble", ""),
                  windows_summary=build.summaries.get("windows-artifacts", ""), windows_transcript=build.profile / "windows-artifacts.transcript.log" if windows else "",
                  parallel_mode=build.parallel, android_native_jobs=getattr(build.opt, "jobs", "unbounded"), android_native_bundle_gate=build.gate,
                  parallel_mem_available_bytes=build.memory, parallel_min_available_bytes=build.opt.minimum,
                  android_native_branch_log=build.run_dir / "android-native-assemble.branch.log" if android else "", windows_branch_log=build.run_dir / "windows-artifacts.branch.log" if windows else "",
                  local_overlay_count=len(build.opt.branches), download_service_started=int(build.download_cleanup), download_port=build.opt.port, download_ttl=build.opt.ttl)
    fields.update(build.outputs)
    for index, (name, head) in enumerate(zip(build.opt.branches, build.branch_heads)):
        fields[f"local_overlay_branch_{index}"] = name
        fields[f"local_overlay_head_{index}"] = head
    values = {"paseo_artifact_" + key: value for key, value in fields.items()}
    values.update({"paseo_build_" + key: value for key, value in dict(request_id=build.request.get("id", ""), request_dir=build.request.get("directory", ""),
                   request_total_seconds=finished - build.request.get("started", build.started), snapshot_main=getattr(build, "ready", {}).get("main_after", ""), frozen_at=build.request.get("frozen", "")).items()})
    write_state(build.run_dir / "result.env", values, "")
    build.download_cleanup = False
    stage(f"complete: selected targets ({fields['targets']}), cleanup, and requested distribution succeeded")
    for key in ("build_version", "total_seconds", "targets", *build.outputs):
        output_key = "BUILD_TOTAL_SECONDS" if key == "total_seconds" else key.upper()
        line(f"PASEO_ARTIFACT_{output_key}={fields[key]}")
    if windows:
        line(f"PASEO_ARTIFACT_WINDOWS_ARCHIVE_COUNT={build.archives}\nPASEO_ARTIFACT_WINDOWS_PRUNED_COUNT={build.pruned}")
    for selected, platform in ((android, "ANDROID"), (windows, "WINDOWS")):
        if selected:
            line(f"PASEO_{platform}_PROFILE_DIR={build.profile}")
    line(f"PASEO_ARTIFACT_RESULT_FILE={build.run_dir / 'result.env'}")


def finish(status):
    if not build:
        return status
    try:
        if not hasattr(build, "log"):
            return status
        for record in list(build.children):
            stop(record)
        cleanup = [restore_terminal, restore_overlay]
        if status and build.download_cleanup:
            cleanup.insert(0, lambda: run(["bash", TOOLS / "serve-dist.sh", "stop"], grace=True))
        for action in cleanup:
            try:
                action()
            except Exception as error:
                line(f"build-paseo-artifacts: cleanup failed: {error}")
                status = status or 1
        file = build.run_dir / "exit-status"
        temporary = file.with_name(file.name + f".tmp.{os.getpid()}")
        temporary.write_text(f"{status}\n")
        temporary.replace(file)
        write_state(build.run_dir / "terminal-state", dict(terminal_state_written=1, terminal_exit_status=status))
        if status:
            (build.run_dir / "result.env").unlink(missing_ok=True)
        if build.request.get("stage_log"):
            stage(f"artifacts:end exit={status} elapsed={int(time.time()) - build.started}s")
        line(f"build-paseo: final exit-status={status}\nPASEO_ARTIFACT_BUILD_STATUS={'failed' if status else 'ready'}\nPASEO_BUILD_RUN_DIR={build.run_dir}\nPASEO_BUILD_LOG={build.log}\nPASEO_BUILD_EXIT_STATUS_FILE={file}")
        if getattr(build, "heartbeat_id", ""):
            line(f"build-paseo: heartbeat status=created; owning agent must delete {build.heartbeat_id} through MCP after consuming terminal state.")
    finally:
        build.lock.close()
        if hasattr(build, "tee"):
            try:
                build.tee.stdin.close()
                build.tee.wait(timeout=1)
            except (BrokenPipeError, subprocess.TimeoutExpired):
                pass
    return status


def interrupted(signum, _frame):
    raise BuildError("build interrupted", 128 + signum)


def main():
    args = sys.argv[1:]
    if args and args[0] == "build-paseo-artifacts.sh":
        args.pop(0)
    opt = options(args)
    if opt is None or not initialize(opt):
        return
    signal.signal(signal.SIGINT, interrupted)
    signal.signal(signal.SIGTERM, interrupted)
    preflight()
    if any(target != "server" for target in opt.targets):
        stage("preflight: validate Expo modules before prepare-build")
        bridge("modules", str(build.root))
    prepare_environment()
    local_overlay()
    prepare_artifacts()
    android_bundle()
    artifact_branches()
    verify_artifacts()
    if opt.serve:
        stage("serve-dist: start download service")
        run(["bash", TOOLS / "serve-dist.sh", *build.serve_args, opt.port, opt.ttl], grace=True)
        build.download_cleanup = True
    result()


status = 0
try:
    main()
except Exception as error:
    status = error.status if isinstance(error, BuildError) else 1
    if build and hasattr(build, "log"):
        line(f"build-paseo-artifacts: {error}")
    else:
        print(f"build-paseo-artifacts: {error}", file=sys.stderr)
try:
    # Cleanup must finish even after SIGINT/SIGTERM, preserving the original status.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    status = finish(status)
except Exception as error:
    print(f"build-paseo-artifacts: terminal cleanup failed: {error}", file=sys.stderr)
    status = status or 1
sys.exit(status)
