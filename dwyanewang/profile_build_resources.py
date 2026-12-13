"""Stream one transient systemd build service and record its cgroup resource use."""
import datetime
import os
import re
import selectors
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from lifecycle import ControlError, command, main, need


WRAPPER = '''import os, subprocess, sys, time
from pathlib import Path
result, grace, *args = sys.argv[1:]
group = next(line.split(':', 2)[2] for line in Path('/proc/self/cgroup').read_text().splitlines() if line.startswith('0:'))
root = Path('/sys/fs/cgroup' + group)
def cpu():
    return next(int(line.split()[1]) for line in (root / 'cpu.stat').read_text().splitlines() if line.startswith('usage_usec '))
cpu_started, started = cpu(), time.time_ns()
status = subprocess.call(['/usr/bin/bash', '-c', '"$@"', 'paseo-profile-command', *args])
finished, cpu_finished = time.time_ns(), cpu()
fields = dict(started_ns=started, finished_ns=finished, exit_status=status if status >= 0 else 128 - status,
              cpu_started_usec=cpu_started, cpu_finished_usec=cpu_finished,
              memory_peak_bytes=(root / 'memory.peak').read_text().strip(),
              swap_peak_bytes=(root / 'memory.swap.peak').read_text().strip())
temporary = Path(result + '.tmp.' + str(os.getpid()))
temporary.write_text(''.join(str(key) + '=' + str(value) + '\\n' for key, value in fields.items()))
temporary.replace(result)
time.sleep(float(grace))
sys.exit(status if status >= 0 else 128 - status)
'''


def options(argv):
    values, index = dict(label="", directory="", interval="1", args=[]), 0
    names = {"--label": "label", "--output-dir": "directory", "--interval": "interval"}
    while index < len(argv):
        flag = argv[index]
        if flag in ["--help", "-h"]:
            print("Usage: bash dwyanewang/profile-build-resources.sh --label NAME --output-dir PATH [--interval SECONDS] -- COMMAND [ARG...]")
            return None
        if flag == "--":
            values["args"] = argv[index + 1:]
            break
        need(flag in names and index + 1 < len(argv), "Unknown argument or missing value: " + flag, 2)
        name = names[flag]
        need(name == "interval" or not values[name], flag + " may only be specified once", 2)
        values[name] = argv[index + 1]
        index += 2
    opt = SimpleNamespace(**values)
    need(re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", opt.label), "--label must match [a-z0-9][a-z0-9-]{0,39}", 2)
    need(opt.directory, "--output-dir is required", 2)
    need(opt.args, "a command is required after --", 2)
    need(re.fullmatch(r"[0-9]+(?:\.[0-9]*)?|\.[0-9]+", opt.interval), "--interval must be a positive number", 2)
    opt.interval = float(opt.interval)
    need(opt.interval > 0, "--interval must be greater than zero", 2)
    return opt


def timestamp():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def scalar(file, fallback=0):
    try:
        return int(file.read_text().strip())
    except (OSError, ValueError):
        return fallback


def cpu_usage(root):
    try:
        return next(int(line.split()[1]) for line in (root / "cpu.stat").read_text().splitlines() if line.startswith("usage_usec "))
    except (OSError, ValueError, StopIteration):
        return 0


class Profile:
    def __init__(self, opt):
        self.opt, self.child, self.selector = opt, None, selectors.DefaultSelector()
        for program in ["systemd-run", "systemctl", "systemd-analyze", "numfmt", "nproc"]:
            need(shutil.which(program), "required command is missing: " + program)
        root = Path("/sys/fs/cgroup")
        need(command(None, "stat", ["-fc", "%T", root]).stdout.strip() == "cgroup2fs", "cgroup v2 is required at /sys/fs/cgroup")
        need({"cpu", "memory", "pids"} <= set((root / "cgroup.controllers").read_text().split()), "required cgroup controller is unavailable")
        need(command(None, "systemctl", ["--user", "show-environment"], allow_failure=True).returncode == 0, "the user systemd manager is unavailable")
        self.output = Path(opt.directory)
        self.output.mkdir(parents=True, exist_ok=True)
        self.output = self.output.resolve()
        self.files = {key: self.output / (opt.label + suffix) for key, suffix in [("samples", ".samples.tsv"), ("summary", ".summary"), ("transcript", ".transcript.log"), ("result", ".command-result")]}
        for file in self.files.values():
            need(not file.exists(), "refusing to overwrite an existing profile: " + str(file))
        self.unit = "paseo-profile-" + opt.label + "-" + time.strftime("%Y%m%d-%H%M%S") + "-" + str(os.getpid())
        self.cores = int(command(None, "nproc").stdout)
        self.started, self.start_ns, self.previous = timestamp(), time.time_ns(), None
        self.count, self.peak, self.minimum = 0, 0, None

    def systemctl(self, *args):
        return command(None, "systemctl", ["--user", *args], allow_failure=True)

    def drain(self, timeout):
        for key, _ in self.selector.select(timeout):
            value = os.read(key.fileobj.fileno(), 65536)
            if value:
                self.transcript.write(value)
                self.transcript.flush()
                sys.stdout.buffer.write(value)
                sys.stdout.buffer.flush()
            else:
                self.selector.unregister(key.fileobj)
                key.fileobj.close()

    def sample(self, root):
        now, cpu = time.time_ns(), cpu_usage(root)
        used = max(0, (cpu - self.previous[1]) * 1000 / (now - self.previous[0])) if self.previous and now > self.previous[0] else 0
        available = next(int(line.split()[1]) * 1024 for line in Path("/proc/meminfo").read_text().splitlines() if line.startswith("MemAvailable:"))
        values = [timestamp(), f"{(now - self.start_ns) / 1e9:.3f}", f"{used:.3f}", f"{used * 100 / self.cores:.3f}"]
        values.extend(scalar(root / file) for file in ["memory.current", "memory.peak", "memory.swap.current", "memory.swap.peak", "pids.current"])
        self.samples.write("\t".join(map(str, [*values, available])) + "\n")
        self.samples.flush()
        self.previous, self.count = (now, cpu), self.count + 1
        self.peak, self.minimum = max(self.peak, used), min(self.minimum, available) if self.minimum is not None else available

    def cleanup(self):
        self.systemctl("stop", self.unit + ".service")
        if self.child and self.child.poll() is None:
            self.child.terminate()
            try:
                self.child.wait(timeout=4)
            except subprocess.TimeoutExpired:
                self.child.kill()
                self.child.wait()
        self.systemctl("stop", self.unit + ".service")
        self.selector.close()

    def timespan(self, text):
        if text:
            result = command(None, "systemd-analyze", ["timespan", text], allow_failure=True)
            lines = result.stdout.splitlines()
            if result.returncode == 0 and len(lines) > 1:
                return lines[1].rsplit(":", 1)[-1].strip()
        return "unknown"

    def summary(self, client_status):
        result = self.files["result"]
        fields = dict(line.split("=", 1) for line in result.read_text().splitlines()) if result.is_file() else {}
        required = ["started_ns", "finished_ns", "exit_status", "cpu_started_usec", "cpu_finished_usec", "memory_peak_bytes", "swap_peak_bytes"]
        valid = all(re.fullmatch(r"[0-9]+", fields.get(key, "")) for key in required)
        status = int(fields["exit_status"]) if fields.get("exit_status", "").isdigit() and int(fields["exit_status"]) <= 255 else client_status
        values = {key: int(fields[key]) for key in required} if valid else {}
        valid = bool(valid and values["exit_status"] <= 255 and values["finished_ns"] > values["started_ns"] and values["cpu_finished_usec"] >= values["cpu_started_usec"] and self.count)
        runtime = (values["finished_ns"] - values["started_ns"]) // 1000 if valid else 0
        valid = valid and runtime > 0
        cpu = values["cpu_finished_usec"] - values["cpu_started_usec"] if valid else 0
        texts = {}
        for line in self.files["transcript"].read_text(errors="replace").splitlines():
            for prefix, key in [("Service runtime: ", "runtime"), ("CPU time consumed: ", "cpu"), ("Memory peak: ", "memory"), ("Memory swap peak: ", "swap")]:
                if line.startswith(prefix):
                    texts[key] = line[len(prefix):]
        for key in ["memory", "swap"]:
            if texts.get(key) != "0B" and command(None, "numfmt", ["--from=iec", texts.get(key, "")], allow_failure=True).returncode:
                texts.pop(key, None)
        data = dict(
            label=self.opt.label, unit=self.unit + ".service", started_at=self.started, finished_at=timestamp(),
            exit_status=status, systemd_run_exit_status=client_status, systemd_cleanup_degraded=int(client_status != status),
            wall_seconds=f"{(time.time_ns() - self.start_ns) / 1e9:.3f}",
            command_wall_seconds=f"{runtime / 1e6:.3f}" if valid else "unknown",
            command_runtime_microseconds=runtime if valid else "unknown",
            service_runtime=texts.get("runtime", "unknown"), service_runtime_microseconds=self.timespan(texts.get("runtime")),
            systemd_cpu_time=texts.get("cpu", "unknown"), systemd_cpu_time_microseconds=self.timespan(texts.get("cpu")),
            cgroup_cpu_time_microseconds=cpu if valid else "unknown", average_cpu_cores=f"{cpu / runtime:.3f}" if valid else "unknown",
            host_cpu_percent=f"{cpu / runtime * 100 / self.cores:.3f}" if valid else "unknown",
            peak_sampled_cpu_cores=f"{self.peak:.3f}", peak_sampled_host_cpu_percent=f"{self.peak * 100 / self.cores:.3f}",
            logical_cpu_count=self.cores, memory_peak=texts.get("memory", "unknown"), memory_peak_bytes=fields.get("memory_peak_bytes", "unknown"),
            swap_peak=texts.get("swap", "unknown"), swap_peak_bytes=fields.get("swap_peak_bytes", "unknown"),
            minimum_host_mem_available_bytes=self.minimum if self.minimum is not None else "unknown", sample_count=self.count,
            samples_file=self.files["samples"], transcript_file=self.files["transcript"], command=shlex.join(self.opt.args),
        )
        self.files["summary"].write_text("".join(f"{key}={value}\n" for key, value in data.items()))
        print("Resource profile: " + str(self.files["summary"]))
        if client_status != status:
            print(f"profile-build-resources: command exit {status} recorded; systemd-run returned {client_status} during cgroup cleanup", file=sys.stderr)
        need(status or valid, "command succeeded, but the systemd resource summary was incomplete")
        return status

    def run(self):
        properties = ["CPUAccounting=yes", "MemoryAccounting=yes", "TasksAccounting=yes", "KillMode=control-group", "TimeoutStopSec=3s"]
        env_args = ["--setenv=" + name for name in os.environ if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)]
        args = [
            "systemd-run", "--user", "--wait", "--pipe", "--collect", "--same-dir",
            "--expand-environment=no", "--unit=" + self.unit,
            *("--property=" + prop for prop in properties), *env_args, "--",
            "/usr/bin/python3", "-B", "-c", WRAPPER, self.files["result"],
            f"{self.opt.interval + 0.25:.3f}", *self.opt.args,
        ]
        header = "timestamp elapsed_seconds cpu_cores host_cpu_percent memory_current_bytes memory_peak_bytes swap_current_bytes swap_peak_bytes pids_current host_mem_available_bytes"
        with self.files["transcript"].open("wb") as self.transcript, self.files["samples"].open("w") as self.samples:
            self.samples.write(header.replace(" ", "\t") + "\n")
            try:
                self.child = subprocess.Popen(list(map(str, args)), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, close_fds=True, env={**os.environ, "LC_ALL": "C"})
                self.selector.register(self.child.stdout, selectors.EVENT_READ)
                group = ""
                for _ in range(200):
                    group = self.systemctl("show", self.unit + ".service", "--property=ControlGroup", "--value").stdout.strip()
                    if group and Path("/sys/fs/cgroup" + group).is_dir():
                        break
                    if self.child.poll() is not None:
                        break
                    self.drain(0.05)
                root = Path("/sys/fs/cgroup" + group)
                need(group and root.is_dir(), "could not locate the transient cgroup for " + self.unit + ".service")
                next_sample = time.monotonic()
                while self.child.poll() is None:
                    if time.monotonic() >= next_sample:
                        if (root / "cpu.stat").exists():
                            self.sample(root)
                        next_sample = time.monotonic() + self.opt.interval
                    self.drain(min(max(0, next_sample - time.monotonic()), 0.1))
                while self.selector.get_map():
                    self.drain(0.1)
                return self.summary(self.child.returncode if self.child.returncode >= 0 else 128 - self.child.returncode)
            finally:
                self.cleanup()


if __name__ == "__main__":
    def execute():
        opt = options(sys.argv[1:])
        return Profile(opt).run() if opt else 0
    sys.exit(main("profile-build-resources", execute))
