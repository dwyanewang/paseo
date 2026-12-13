"""Real Git, files and subprocess primitives shared by build-control integration suites."""
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile

PROJECT = Path(__file__).resolve().parents[2]


def run(cwd, program, *args, env=None):
    return subprocess.run([str(program), *map(str, args)], cwd=cwd,
                          env={**os.environ, **(env or {})}, text=True,
                          capture_output=True, timeout=30, close_fds=True)


def ok(result, status=0):
    assert result.returncode == status, f"exit {result.returncode}, expected {status}\n{result.stdout}\n{result.stderr}"
    return result


def git(root, *args):
    return ok(run(root, "git", *args)).stdout.strip()


def write(root, file, content=""):
    path = Path(root) / file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content if isinstance(content, bytes) else str(content).encode())
    return path


def read(root, file):
    return (Path(root) / file).read_bytes().decode("utf8", errors="replace")


def commit(root, message, *paths):
    git(root, "add", *paths)
    git(root, "commit", "-m", message)


def executable(file, source):
    file = write(Path(file).parent, Path(file).name, source)
    file.chmod(0o755)


def copy_controls(destination):
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    for source in (PROJECT / "dwyanewang").iterdir():
        target = destination / source.name
        if source.is_file() and source.suffix in (".mjs", ".sh", ".py") and not target.exists():
            shutil.copyfile(source, target)


def npm_fixture(file, mode):
    source = PROJECT / "scripts/test-support/npm-fixture.mjs"
    executable(file, f'#!/usr/bin/env bash\nexec node {shlex.quote(str(source))} {shlex.quote(mode)} 10.9.0 "$@"\n')


def seed(root, *, package_json=None, ignore=".dev/\npackages/**/dist/\n", workspaces=(), files=None, message=None):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-b", "main")
    git(root, "config", "user.name", "Test User")
    git(root, "config", "user.email", "test@example.com")
    import json
    base = {".gitignore": ignore, ".tool-versions": "nodejs 22.20.0\n",
            ".mise.toml": '[tools]\nnodejs = "22.20.0"\n',
            "package.json": json.dumps(package_json or {"version": "1.2.3"}, separators=(",", ":")) + "\n",
            "package-lock.json": '{"lockfileVersion":3}\n',
            "scripts/postinstall-patches.mjs": "const patchedPackages = [];\n"}
    base.update({f"packages/{name}/package.json": f'{{"name":"{name}"}}\n' for name in workspaces})
    base.update(files or {})
    for file, content in base.items():
        write(root, file, content)
    if message:
        commit(root, message, ".")


def clone_repo(source, destination, *, bare=False, user="Upstream User", email="upstream@example.com", branch=None):
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    git(destination.parent, "clone", *( ["--bare"] if bare else []), *( ["--branch", branch] if branch else []), source, destination)
    if not bare:
        git(destination, "config", "user.name", user)
        git(destination, "config", "user.email", email)
    return destination


def add_remotes(root, directories, *, fetch=False):
    for destination in directories.values():
        clone_repo(root, destination, bare=True)
    for name, destination in directories.items():
        git(root, "remote", "add", name, destination)
    if fetch:
        for name in directories:
            git(root, "fetch", name)


def mise_fixture(file, *, log_env=None, prefix="", install_output=""):
    log = f'printf "%s\\n" {shlex.quote(prefix)}"$*" >>"${log_env}"' if log_env else ":"
    install = f'printf "%s\\n" {shlex.quote(install_output)}' if install_output else ":"
    executable(file, f'#!/usr/bin/env bash\nset -euo pipefail\n{log}\ncase "${{1:-}}" in\ninstall) {install} ;;\nactivate) : ;;\n*) exit 2 ;;\nesac\n')


def faulting_chmod(file, *, failure_env=None, basename_env=None, pattern="", status=6):
    match = (f'-n "${{{basename_env}:-}}" && "$*" == *"${basename_env}.tmp."*' if basename_env
             else f'"${{{failure_env}:-}}" == 1 && "$*" == *{shlex.quote(pattern)}*')
    executable(file, f'#!/usr/bin/env bash\nset -euo pipefail\nif [[ {match} ]]; then exit {status}; fi\nexec /usr/bin/chmod "$@"\n')


def has(actual, *patterns):
    for pattern in patterns:
        assert re.search(pattern, actual, re.M), f"missing {pattern!r}\n{actual}"


def lacks(actual, *patterns):
    for pattern in patterns:
        assert not re.search(pattern, actual, re.M), f"unexpected {pattern!r}\n{actual}"


@contextmanager
def sandbox(prefix):
    root = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


@contextmanager
def held_lock(file):
    file = Path(file)
    file.parent.mkdir(parents=True, exist_ok=True)
    with file.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield lock
