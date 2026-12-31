"""Report whole-runner pressure, including Gradle, Metro, and Ninja subprocesses."""
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path


def cpu_ticks():
    # Linux counts guest time in user/nice already. Treat iowait as idle.
    with open("/proc/stat") as stats:
        ticks = [int(value) for value in stats.readline().split()[1:9]]
    return sum(ticks), ticks[3] + ticks[4]


def busy_percent(before, after):
    total = after[0] - before[0]
    idle = after[1] - before[1]
    return 100 * (total - idle) / total if total else 0


def profile(label, command):
    started = time.monotonic()
    initial = previous = cpu_ticks()
    peak_cpu = peak_memory = 0
    min_disk = shutil.disk_usage(".").free
    next_report = 60
    with subprocess.Popen(command) as process:
        while process.poll() is None:
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            elapsed = time.monotonic() - started
            current = cpu_ticks()
            cpu = busy_percent(previous, current)
            previous = current
            peak_cpu = max(peak_cpu, cpu)
            memory = {line.split()[0]: int(line.split()[1]) for line in Path("/proc/meminfo").read_text().splitlines()}
            used = (memory["MemTotal:"] - memory["MemAvailable:"]) / 2**20
            peak_memory = max(peak_memory, used)
            min_disk = min(min_disk, shutil.disk_usage(".").free)
            if elapsed >= next_report:
                print(f"[{label} {elapsed:.0f}s] runner CPU {cpu:.0f}%, RAM used {used:.1f} GiB", flush=True)
                next_report += 60

    summary = (f"Android {label} finished in {time.monotonic() - started:.1f}s. "
               f"Runner CPU {busy_percent(initial, previous):.0f}% average, {peak_cpu:.0f}% peak. "
               f"Peak RAM used {peak_memory:.1f} GiB. Minimum free disk {min_disk / 2**30:.1f} GiB.")
    print(summary)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as output:
        print(summary, file=output)
    return process.returncode if process.returncode >= 0 else 128 - process.returncode


if __name__ == "__main__":
    sys.exit(profile(sys.argv[1], sys.argv[2:]))
