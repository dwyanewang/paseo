"""Serve only the artifacts produced after this request's build marker."""
import functools
import http.server
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from lifecycle import ControlError, atomic_write, command, main, need

ROOT = Path(os.environ.get("PASEO_BUILD_ROOT", "/home/yangfei/Projects/paseo"))
RUNTIME = ROOT / ".dev/serve-dist"
DIST, STATE, STAMP = (RUNTIME / name for name in ("dist", "server.state", "build.started"))
SCRIPT = str(Path(__file__).resolve())


def number(value, label, maximum):
    need(re.fullmatch(r"[0-9]+", value), f"{label}必须是数字: {value}")
    value = int(value)
    need(1 <= value <= maximum, f"{label}必须在 1..{maximum}: {value}")
    return value


def port_number(value):
    port = number(value, "端口", 65535)
    need(port != 6767, "拒绝使用 6767：这是 Paseo 主 daemon 端口")
    return port


def listening(port):
    return bool(command(None, "ss", ["-H", "-ltn", f"sport = :{port}"], allow_failure=True).stdout.strip())


def owned_state():
    try:
        pid, port, ttl, started = map(int, STATE.read_text().split())
        if os.getpgid(pid) != pid or os.getsid(pid) != pid:
            return None
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        # COMPAT(serveDistWorker): v0.20.3, preserve active Bash workers until 2027-06-13.
        scripts = {SCRIPT.encode(), str(Path(SCRIPT).with_name("serve-dist.sh")).encode()}
        if any(argv[index] in scripts and argv[index + 1] == b"__serve" for index in range(len(argv) - 1)):
            return pid, port, ttl, started
    except (OSError, ValueError):
        pass
    return None


def session_pids(sid):
    rows = command(None, "ps", ["-eo", "pid=,sid=,stat="], allow_failure=True).stdout.splitlines()
    return [int(pid) for pid, session, state in map(str.split, rows) if int(session) == sid and not state.startswith("Z")]


def stop_owned():
    state = owned_state()
    if not state:
        return None
    pid = state[0]
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for member in session_pids(pid):
            try:
                os.kill(member, sig)
            except ProcessLookupError:
                pass
        for _ in range(30):
            if not session_pids(pid):
                STATE.unlink(missing_ok=True)
                shutil.rmtree(DIST, ignore_errors=True)
                return pid
            time.sleep(0.1)
    raise ControlError("受管下载服务会话未退出；保留状态以便安全排查")


def serve_internal(port, ttl):
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(DIST))
    server = http.server.ThreadingHTTPServer(("0.0.0.0", port), handler)
    server.timeout = 0.5
    deadline = time.monotonic() + ttl
    try:
        while time.monotonic() < deadline:
            server.handle_request()
    finally:
        server.server_close()
        if STATE.exists() and STATE.read_text().split()[0] == str(os.getpid()):
            STATE.unlink()
        shutil.rmtree(DIST, ignore_errors=True)


def targets(values):
    selected = set()
    while values and values[0] == "--target":
        need(len(values) >= 2, "--target 缺少值")
        target = values[1]
        need(target in ("android", "windows", "desktop", "all"), f"未知分发目标: {target}（仅支持 android、windows/desktop 或 all）")
        selected.update(("android", "windows") if target == "all" else ("windows" if target == "desktop" else target,))
        del values[:2]
    return selected


def artifacts():
    package = ROOT / "package.json"
    need(package.is_file(), f"找不到版本源: {package}")
    version = json.loads(package.read_text()).get("version")
    need(isinstance(version, str) and re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z.+-]*", version), f"无法从 {package} 读取安全版本号")
    return version, {
        "android": ROOT / "packages/app/android/app/build/outputs/apk/release/app-release.apk",
        "windows": ROOT / f"packages/desktop/release/Paseo-Setup-{version}-x64.zip",
    }


def build_targets(version, selected):
    need(STAMP.is_file(), f"缺少本轮构建标记；先运行: bash {Path(SCRIPT).with_name('serve-dist.sh')} prepare-build")
    rows = STAMP.read_text().splitlines()
    need(rows, "无法读取本轮构建标记")
    if rows[0] == "paseo-serve-dist-v2":
        need(len(rows) == 3, "本轮构建标记包含多余数据")
        _, stamp_version, stamp_targets = rows
    else:
        # COMPAT(serveDistStamp): v0.20.3, accept the old two-target marker until 2027-06-13.
        stamp_version, stamp_targets = rows[0], "android,windows"
    need(stamp_targets in ("android", "windows", "android,windows"), f"本轮构建标记包含无效目标: {stamp_targets}")
    need(stamp_version == version, f"构建标记版本是 {stamp_version}，当前版本是 {version}；请重新打包")
    selected = selected or set(stamp_targets.split(","))
    need(",".join(sorted(selected)) == stamp_targets, f"请求分发目标是 {','.join(sorted(selected))}，本轮构建目标是 {stamp_targets}")
    return selected


def refresh_files(version, selected, sources):
    DIST.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="stage.", dir=RUNTIME) as staging:
        for target in selected:
            filename = f"paseo-android-{version}.apk" if target == "android" else f"paseo-desktop-win-x64-{version}.zip"
            shutil.copyfile(sources[target], Path(staging) / filename)
        for file in DIST.iterdir():
            if file.is_file():
                file.unlink()
        for file in Path(staging).iterdir():
            file.replace(DIST / file.name)


def first_line(program, args):
    result = command(None, program, args, allow_failure=True)
    return result.stdout.splitlines()[0] if result.stdout.strip() else ""


def tailnet_ip():
    if os.environ.get("PASEO_SKIP_TAILSCALE") == "1":
        return ""
    if shutil.which("tailscale"):
        address = first_line("tailscale", ["ip", "-4"])
        if address:
            return address
    if not shutil.which("docker"):
        return ""
    container = "paseo-tailscale-download"
    if first_line("docker", ["inspect", "--format", '{{index .Config.Labels "com.paseo.purpose"}}', container]) != "artifact-download":
        return ""
    if first_line("docker", ["inspect", "--format", "{{.State.Running}}", container]) != "true":
        if command(None, "docker", ["start", container], allow_failure=True).returncode:
            return ""
    for _ in range(5):
        address = first_line("docker", ["exec", container, "tailscale", "--socket=/tmp/tailscaled.sock", "ip", "-4"])
        if address:
            return address
        time.sleep(1)
    return ""


def show_access(port):
    addresses = re.findall(r"inet ([0-9.]+)", command(None, "ip", ["-4", "addr", "show"], allow_failure=True).stdout)
    address = next((ip for ip in addresses if not ip.startswith(("127.", "198.18."))), "<VM_IP>")
    print(f" 物理机浏览器访问:  http://{address}:{port}/")
    tailnet = tailnet_ip()
    print(f" Tailscale 私有直连: http://{tailnet}:{port}/" if tailnet else " Tailscale: 未就绪（不影响局域网下载）")


def run():
    values = sys.argv[1:]
    action = values.pop(0) if values and values[0] in ("prepare-build", "stop", "keep", "restart", "__serve", "-h", "--help") else "serve"
    if action in ("-h", "--help"):
        print("用法: serve-dist.sh prepare-build [--target TARGET] | [keep|restart] [--target TARGET] [PORT=8800] [TTL=10800] | stop")
        return
    if action == "__serve":
        need(len(values) == 2, "invalid internal arguments", 2)
        return serve_internal(port_number(values[0]), number(values[1], "存活秒数", 604800))
    if action == "stop":
        need(not values, "stop 不接受端口参数")
        pid = stop_owned()
        if pid:
            print(f"已停服 (PID={pid}) 并清理分发目录")
        else:
            STATE.unlink(missing_ok=True)
            print("未发现本脚本管理的下载服务；未触碰其他进程")
        return
    selected = targets(values)
    if action == "prepare-build":
        need(not values, "prepare-build 只接受 --target 参数")
        version, sources = artifacts()
        selected = selected or {"android", "windows"}
        for target in selected:
            sources[target].unlink(missing_ok=True)
        atomic_write(STAMP, f"paseo-serve-dist-v2\n{version}\n{','.join(sorted(selected))}\n")
        print(f"✅ 已开始 Paseo {version} 构建并清除所选目标产物 ({','.join(sorted(selected))})")
        return
    need(len(values) <= 2, "参数过多；使用 --help 查看用法")
    port, ttl = port_number(values[0] if values else "8800"), number(values[1] if len(values) == 2 else "10800", "存活秒数", 604800)
    version, sources = artifacts()
    selected = build_targets(version, selected)
    for target in selected:
        label = "APK" if target == "android" else "Windows zip"
        file = sources[target]
        need(file.is_file(), f"找不到本轮 {label}: {file}")
        need(file.stat().st_mtime_ns > STAMP.stat().st_mtime_ns, f"{label} 早于本轮构建标记，拒绝分发旧包: {file}")
    RUNTIME.mkdir(parents=True, exist_ok=True)
    state = owned_state()
    if state and action == "keep":
        need(state[1] == port, f"已有受管服务在端口 {state[1]}，keep 不能改为 {port}")
        need(listening(port), f"受管进程存在但端口 {port} 未监听；请先 stop 后重试")
        refresh_files(version, selected, sources)
        remaining = max(0, state[2] - (int(time.time()) - state[3]))
        print(f" ♻️  已沿用端口 {port} 的服务并刷新本轮产物，剩余存活约 {remaining // 3600}h{remaining % 3600 // 60}m\n 版本: {version}")
        return show_access(port)
    if state:
        stop_owned()
    else:
        STATE.unlink(missing_ok=True)
    need(not listening(port), f"端口 {port} 已被其他进程占用；为避免误杀，拒绝启动")
    refresh_files(version, selected, sources)
    with open(RUNTIME / "http.log", "wb") as log:
        worker = subprocess.Popen([sys.executable, "-B", SCRIPT, "__serve", str(port), str(ttl)], stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    atomic_write(STATE, f"{worker.pid} {port} {ttl} {int(time.time())}\n")
    for _ in range(30):
        if worker.poll() is not None:
            break
        if listening(port):
            print(f" ✅ Paseo 下载服务已启动并确认监听\n 版本: {version}   目标: {','.join(sorted(selected))}   端口: {port}\n 存活: {ttl}s，到点自动停服并清理")
            show_access(port)
            for target in sorted(selected):
                filename = f"paseo-android-{version}.apk" if target == "android" else f"paseo-desktop-win-x64-{version}.zip"
                print(f"   - {filename}")
            print(f" 提前停服: bash {Path(SCRIPT).with_name('serve-dist.sh')} stop")
            return
        time.sleep(0.1)
    stop_owned()
    STATE.unlink(missing_ok=True)
    shutil.rmtree(DIST, ignore_errors=True)
    raise ControlError(f"下载服务启动失败；查看日志: {RUNTIME / 'http.log'}")


if __name__ == "__main__":
    sys.exit(main("serve-dist", run))
