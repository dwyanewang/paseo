"""Shared synchronous Git, sourceable state, and lock primitives for rw lifecycle."""
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

BUILD_BRANCH = "build-paseo/clients"
RESERVED_BRANCHES = {"main", "rw-base", "rw-main", "chore/build-paseo", BUILD_BRANCH}

if os.name == "nt":
    import msvcrt

    # Use Git for Windows' Bash for the existing sourceable operation records.
    git_exe = shutil.which("git")
    if git_exe:
        git_root = Path(git_exe).resolve().parents[1]
        os.environ["PATH"] = os.pathsep.join([str(git_root / "bin"), os.environ["PATH"], str(git_root / "usr/bin")])
else:
    import fcntl


class ControlError(Exception):
    def __init__(self, message, status=1):
        super().__init__(message)
        self.status = status


def need(condition, message, status=1):
    if not condition:
        raise ControlError(message, status)


def lock_options():
    fd = os.environ.get("PASEO_LIFECYCLE_LOCK_FD")
    if not fd:
        return {}
    if os.name == "nt":
        startup = subprocess.STARTUPINFO()
        startup.lpAttributeList = {"handle_list": [int(fd)]}
        return {"startupinfo": startup}
    return {"pass_fds": (int(fd),)}


def control_script(control, name):
    return [sys.executable, "-X", "utf8", "-B", Path(control) / "dwyanewang" / name]


def command(root, program, args=(), *, input=None, allow_failure=False, env=None):
    result = subprocess.run([program, *map(str, args)], cwd=root, input=input,
                            text=not isinstance(input, bytes), capture_output=True,
                            env={**os.environ, **(env or {})},
                            **lock_options())
    if not allow_failure and result.returncode:
        raise ControlError(f"{program}: {result.stderr}", result.returncode)
    return result


def git(root, *args):
    return command(root, "git", args).stdout.rstrip("\n")


def tip(root, ref):
    result = command(root, "git", ["rev-parse", "--verify", ref], allow_failure=True)
    return result.stdout.strip() if result.returncode == 0 else ""


def contains(root, older, newer):
    return command(root, "git", ["merge-base", "--is-ancestor", older, newer], allow_failure=True).returncode == 0


def object_hash(root, content):
    data = content.encode() if isinstance(content, str) else content
    return command(root, "git", ["hash-object", "--stdin"], input=data).stdout.decode().strip()


def invoke(root, program, args, env=None):
    result = command(root, program, args, allow_failure=True, env=env)
    print(result.stdout, end="", flush=True)
    print(result.stderr, end="", file=__import__("sys").stderr, flush=True)
    return result.returncode


def atomic_write(file, content, mode=0o600):
    file = Path(file)
    file.parent.mkdir(parents=True, exist_ok=True)
    temporary = file.with_name(f"{file.name}.tmp.{uuid.uuid4()}")
    try:
        with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as output:
            output.write(content.encode() if isinstance(content, str) else content)
        # Windows maps chmod(0400) to read-only, preventing atomic replacement and cleanup.
        if os.name != "nt":
            command(None, "chmod", [f"{mode:o}", temporary])
        temporary.replace(file)
    finally:
        temporary.unlink(missing_ok=True)


# COMPAT(lifecycleShellState): v0.20.3, preserve Bash v1 requests until 2027-06-13.
def state_text(state):
    records = []
    for name, value in state.items():
        need(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name), f"invalid state name: {name}")
        values = value if isinstance(value, list) else [str(value)]
        records.extend(["a" if isinstance(value, list) else "s", name, str(len(values)), *values])
    script = r'''set -euo pipefail
while IFS= read -r -d '' type && IFS= read -r -d '' name && IFS= read -r -d '' count; do
  printf '%s=' "$name"
  [[ "$type" != a ]] || printf '('
  for ((index=0; index<count; index++)); do
    IFS= read -r -d '' value
    [[ "$type" != a ]] || printf ' '
    printf '%q' "$value"
  done
  [[ "$type" != a ]] || printf ' )'
  printf '\n'
done'''
    return command(None, "bash", ["-c", script], input="\0".join(records) + "\0").stdout


def read_state(file):
    file = Path(file)
    if not file.exists():
        return {}
    names = list(dict.fromkeys(re.findall(r"^([A-Za-z_][A-Za-z0-9_]*)=", file.read_text(), re.M)))
    script = r'''set -euo pipefail
source "$1"
while IFS= read -r -d '' state_name; do
  declare -n state_value="$state_name"
  if [[ $(declare -p "$state_name") == 'declare -a '* ]]; then
    printf 'a\0%s\0%s\0' "$state_name" "${#state_value[@]}"
    ((${#state_value[@]} == 0)) || printf '%s\0' "${state_value[@]}"
  else
    printf 's\0%s\0%s\0%s\0' "$state_name" 1 "$state_value"
  fi
  unset -n state_value
done'''
    tokens = command(None, "bash", ["-c", script, "state-reader", file.as_posix()], input="".join(name + "\0" for name in names)).stdout.split("\0")
    result, index = {}, 0
    while index < len(tokens) - 1:
        kind, name, count = tokens[index:index + 3]
        count = int(count)
        values = tokens[index + 3:index + 3 + count]
        result[name] = values if kind == "a" else values[0]
        index += 3 + count
    return result


def write_state(file, state, mode=0o600):
    atomic_write(file, state_text(state), mode)


def prefixed(prefix, **fields):
    return {prefix + key: value for key, value in fields.items()}


def clean(root):
    need(git(root, "status", "--porcelain") == "", f"worktree is not clean: {root}")


def worktree_for(control, branch):
    for record in git(control, "worktree", "list", "--porcelain").split("\n\n"):
        if f"branch refs/heads/{branch}" in record.splitlines():
            return Path(record.splitlines()[0][9:])
    return None


def clean_branch(control, branch):
    root = worktree_for(control, branch)
    if root:
        clean(root)


def same_repository(control, root):
    def common(directory):
        return (Path(directory) / git(directory, "rev-parse", "--git-common-dir")).resolve()
    need(common(control) == common(root), "control and build worktrees do not belong to the same repository")


def frozen_inputs(root, main, heads=()):
    need(re.fullmatch(r"[0-9a-f]{40}", main) and tip(root, "refs/heads/main") == main, "frozen main validation failed")
    need(tip(root, "refs/remotes/upstream/main"), "frozen main validation requires upstream/main")
    for ref in ["refs/remotes/upstream/main", "refs/remotes/origin/main"]:
        remote = tip(root, ref)
        need(not remote or contains(root, main, remote), f"main is outside {ref}")
    for name, head in heads:
        for base in git(root, "merge-base", "--all", "refs/remotes/upstream/main", head).splitlines():
            need(contains(root, base, main), f"{name} introduces upstream {base} beyond frozen main {main}; rebase onto the snapshot or refresh the request.")


def load_operation(root, request, kind):
    request = Path(request).resolve()
    need(request.is_file(), f"operation request is not a file: {request}")
    token, directory = request.stem, request.parent
    need(re.fullmatch(r"[0-9a-f]{40}", token) and request.name == token + ".env" and directory.name == token, "operation request filename is invalid")
    need(object_hash(root, request.read_bytes()) == token, "operation request content does not match its token")
    need(directory.parent == Path(root).parent / f".paseo-rw-{kind}-operations", "operation request is outside this build root operation directory")
    state = {**read_state(request), **read_state(directory / "meta.env" if kind == "main" else str(request) + ".meta")}
    need(state.get("operation_worktree") == str(directory / "worktree") and state.get("operation_branch_name") == f"rw-{kind}-operation-{token}", "operation metadata does not match its request")
    return {**state, "request": str(request), "directory": directory}


def remove_worktree(control, operation):
    if Path(operation["operation_worktree"]).exists():
        git(control, "worktree", "remove", "--force", operation["operation_worktree"])
    if tip(control, "refs/heads/" + operation["operation_branch_name"]):
        git(control, "branch", "-D", operation["operation_branch_name"])


def lock(root, inherited=None):
    file = Path(root) / ".dev/build-paseo-artifacts.lock"
    file.parent.mkdir(parents=True, exist_ok=True)
    if inherited:
        handle = int(inherited)
        fd = msvcrt.open_osfhandle(handle, os.O_WRONLY) if os.name == "nt" else handle
        need(os.path.samefile(fd, file), "inherited build lock does not match the build root")
    else:
        fd = os.open(file, os.O_CREAT | os.O_WRONLY, 0o600)
        try:
            if os.name == "nt":
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError):
            os.close(fd)
            raise ControlError(f"another build-paseo workflow already owns the build root: {root}") from None
    if os.name == "nt":
        os.set_inheritable(fd, True)
        fd = msvcrt.get_osfhandle(fd)
    os.environ["PASEO_LIFECYCLE_LOCK_FD"] = str(fd)
    return fd


def stage(event):
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S %z')}] attempt={os.environ.get('PASEO_BUILD_ATTEMPT', os.getpid())} {event}"
    print(line, flush=True)
    if os.environ.get("PASEO_BUILD_REQUEST_STAGE_LOG"):
        with open(os.environ["PASEO_BUILD_REQUEST_STAGE_LOG"], "a") as output:
            output.write(line + "\n")


def interrupt(name, point, status):
    if os.environ.get(name) == point:
        raise ControlError(f"Injected interruption: {name} at {point}.", status)


def emit(**fields):
    for key, value in fields.items():
        print(f"{key}={value}", flush=True)


def main(name, action):
    import sys
    def interrupted(signum, _frame):
        raise ControlError("interrupted", 130 if signum == signal.SIGINT else 143)
    signal.signal(signal.SIGINT, interrupted)
    signal.signal(signal.SIGTERM, interrupted)
    try:
        return action() or 0
    except (ControlError, OSError, ValueError, KeyError) as error:
        print(f"{name}: {error}", file=sys.stderr, flush=True)
        return getattr(error, "status", 1)
