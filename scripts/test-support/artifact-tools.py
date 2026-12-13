"""Deterministic external tool protocols for artifact orchestration fixtures."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

ENV = os.environ
ROLE, ARGS = sys.argv[1], sys.argv[2:]
ROOT = Path(ENV["PASEO_TEST_BUILD_ROOT"])
VERSION = json.loads((ROOT / "package.json").read_text())["version"]
APK = ROOT / "packages/app/android/app/build/outputs/apk/release/app-release.apk"
ZIP = ROOT / f"packages/desktop/release/Paseo-Setup-{VERSION}-x64.zip"


def write(file, content=""):
    file = Path(file)
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(content)


def log(label, args):
    with open(ENV["PASEO_TEST_COMMAND_LOG"], "a") as output:
        output.write(label + "|" + " ".join(args) + "\n")


def block(platform):
    if ENV.get(f"PASEO_TEST_BLOCK_{platform}") != "1":
        return
    def terminated(_signal, _frame):
        write(ENV[f"PASEO_TEST_{platform}_TERMINATED_FILE"], "terminated")
        sys.exit(143)
    signal.signal(signal.SIGTERM, terminated)
    write(ENV[f"PASEO_TEST_{platform}_BLOCK_STARTED_FILE"])
    while True:
        time.sleep(1)


def profile():
    label = ARGS[ARGS.index("--label") + 1]
    output = Path(ARGS[ARGS.index("--output-dir") + 1])
    command = ARGS[ARGS.index("--") + 1:]
    log("profile", [label + "|" + " ".join(command)])
    output.mkdir(parents=True, exist_ok=True)
    transcript = output / f"{label}.transcript.log"
    sync = Path(ENV["PASEO_TEST_PARALLEL_SYNC_DIR"]) if ENV.get("PASEO_TEST_PARALLEL_SYNC_DIR") else None
    if label == "android-metro-hermes":
        for directory in json.loads(ENV["PASEO_TEST_BUNDLE_DIRECTORIES"]):
            write(Path("app/build/generated/assets") / directory / "index.android.bundle", "bundle\n")
        write(transcript, "BUILD SUCCESSFUL\n")
    else:
        if sync:
            write(sync / (label + ".started"))
        if ENV.get("PASEO_TEST_FAIL_LABEL") == label:
            time.sleep(float(ENV.get("PASEO_TEST_FAIL_DELAY_SECONDS", "0")))
            sys.exit(7)
        if label == "android-native-assemble":
            state = ENV.get("PASEO_TEST_NATIVE_BUNDLE_STATE", "UP-TO-DATE")
            gate = "> Task :app:createBundleReleaseJsAndAssets" + ("" if state == "EXECUTED" else " " + state)
            write(transcript, gate + "\n")
            print(gate, flush=True)
            if sync:
                write(sync / "android-native-assemble.gate")
                for _ in range(200):
                    if (sync / "windows-artifacts.started").exists():
                        break
                    time.sleep(0.01)
                else:
                    sys.exit(9)
            block("NATIVE")
            write(APK, "apk\n")
            with transcript.open("a") as stream:
                stream.write("BUILD SUCCESSFUL\n")
            print("BUILD SUCCESSFUL", flush=True)
        else:
            if sync and not (sync / "android-native-assemble.gate").exists():
                sys.exit(9)
            block("WINDOWS")
            result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            transcript.write_bytes(result.stdout)
            sys.stdout.buffer.write(result.stdout)
            sys.stdout.flush()
            if result.returncode:
                sys.exit(result.returncode)
    mode = ENV.get("PASEO_TEST_BAD_SUMMARY_MODE", "") if ENV.get("PASEO_TEST_BAD_SUMMARY_LABEL") == label else ""
    summary = dict(exit_status=9 if mode == "nonzero" else 0, systemd_cleanup_degraded=0,
                   command_wall_seconds="1.000", average_cpu_cores="2.000", host_cpu_percent="10.000",
                   peak_sampled_cpu_cores="4.000", memory_peak_bytes=1024, swap_peak_bytes=0,
                   minimum_host_mem_available_bytes=17179869184)
    if mode == "missing-key":
        del summary["host_cpu_percent"]
    write(output / f"{label}.summary", "".join(f"{key}={value}\n" for key, value in summary.items()))


if ROLE == "profile-build-resources":
    profile()
else:
    log({"serve-dist": "serve", "configure-android-build": "configure"}.get(ROLE, ROLE), ARGS)
    if ROLE == "serve-dist":
        if ARGS and ARGS[0] == "prepare-build":
            targets = [ARGS[2]] if len(ARGS) > 1 and ARGS[1] == "--target" else ["android", "windows"]
            for target, file in (("android", APK), ("windows", ZIP)):
                if target in targets:
                    file.unlink(missing_ok=True)
        else:
            if ENV.get("PASEO_TEST_LONG_LIVED_DOWNLOAD_PID_FILE"):
                child = subprocess.Popen(["sleep", "30"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                write(ENV["PASEO_TEST_LONG_LIVED_DOWNLOAD_PID_FILE"], f"{child.pid}\n")
            print("物理机浏览器访问: http://127.0.0.1:8800/")
    elif ROLE == "npx":
        if "expo" in ARGS and "prebuild" in ARGS:
            (ROOT / "packages/app/android").mkdir(parents=True, exist_ok=True)
        if "electron-builder" in ARGS:
            write(ZIP, "zip\n")
    elif ROLE == "paseo" and ARGS[:2] == ["heartbeat", "create"]:
        print('{"id":"fixture-heartbeat"}')
