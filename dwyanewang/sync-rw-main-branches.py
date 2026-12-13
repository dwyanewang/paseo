#!/usr/bin/env python3
"""Synchronize overlay metadata only after accepting exact semantic review ranges."""
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
from types import SimpleNamespace as State
from lifecycle import (atomic_write, command, contains, frozen_inputs, git,
                       main as run_control, need, object_hash, stage, tip)

MANIFEST = "dwyanewang/rw-main-branches.txt"
SHA = re.compile(r"[0-9a-f]{40}")
PR = re.compile(r"#\s*PR\s*#([1-9][0-9]*)(?:\s|$)")
ROOT = Path(git(Path(__file__).resolve().parent, "rev-parse", "--show-toplevel"))


def text(file):
    return Path(file).read_bytes().decode("utf8", errors="replace")


def has_text(file):
    return Path(file).is_file() and Path(file).stat().st_size > 0


def check(*args):
    return command(ROOT, "git", args, allow_failure=True).returncode == 0


def digest(content):
    return object_hash(ROOT, content)


def options(args):
    opt = State(additions=[], removals=set(), updates={}, heads={}, dry=False,
                mergeability=False, frozen="", accepted_main="", accepted_request="", record=None)
    arity = {"--add-pr": 1, "--add-branch": 1, "--remove-branch": 1, "--update-pr": 2,
             "--frozen-main": 1, "--accept-main-review": 1, "--accept-branch-head": 2,
             "--accept-review-request": 1, "--record-review-result": 4}
    while args:
        flag = args.pop(0)
        if flag in ("--help", "-h"):
            print("Usage: bash dwyanewang/sync-rw-main-branches.sh [options]\n" +
                  "\n".join(arity) + "\n--check-mergeability\n--dry-run")
            return None
        if flag in ("--dry-run", "--check-mergeability"):
            setattr(opt, "dry" if flag == "--dry-run" else "mergeability", True)
            continue
        need(flag in arity and len(args) >= arity[flag], f"Missing value or unknown option: {flag}", 2)
        values, args = args[:arity[flag]], args[arity[flag]:]
        value = values[0]
        if flag in ("--add-pr", "--add-branch"):
            need(flag != "--add-pr" or re.fullmatch(r"[1-9][0-9]*", value), f"Invalid PR number: {value}", 2)
            opt.additions.append(("pr" if flag == "--add-pr" else "branch", value))
        elif flag == "--remove-branch":
            need(value not in opt.removals, f"Duplicate --remove-branch value: {value}", 2)
            opt.removals.add(value)
        elif flag == "--update-pr":
            need(re.fullmatch(r"[1-9][0-9]*", values[1]) and value not in opt.updates and check("check-ref-format", "--branch", value), f"Invalid --update-pr: {value}", 2)
            opt.updates[value] = values[1]
        elif flag == "--accept-branch-head":
            need(value not in opt.heads, f"Duplicate expected branch: {value}", 2)
            opt.heads[value] = values[1]
        elif flag == "--record-review-result":
            need(not opt.record and values[2] in ("keep", "remove"), "Invalid review result", 2)
            opt.record = values
        else:
            key = {"--frozen-main": "frozen", "--accept-main-review": "accepted_main", "--accept-review-request": "accepted_request"}[flag]
            need(not getattr(opt, key), f"{flag} may only be specified once", 2)
            setattr(opt, key, value)
    return opt


def load_request(file):
    need(Path(file).is_file(), f"review request is not a file: {file}")
    file = Path(file).resolve()
    need(re.fullmatch(r"[0-9a-f]{40}\.tsv", file.name), f"review request filename is not a content token: {file}")
    content = text(file)
    need(digest(content) == file.stem, f"review request content does not match its token: {file}")
    rows = [line.split("\t") for line in content.rstrip().split("\n")]
    need(rows[0] == ["paseo-rw-main-review-request", "1"], "review request is missing its version record")
    need(len(rows) > 1 and len(rows[1]) == 2 and rows[1][0] == "main" and SHA.fullmatch(rows[1][1]), "review request is missing its main record")
    main, branches = rows[1][1], {}
    for row in rows[2:]:
        need(len(row) == 6 and row[0] == "branch" and all(SHA.fullmatch(value) for value in row[2:]), "malformed review request branch record")
        need(row[1] not in branches and check("check-ref-format", "--branch", row[1]), f"duplicate or invalid branch in review request: {row[1]}")
        need(row[3] == main, f"review request branch main does not match its main record: {row[1]}")
        branches[row[1]] = row
    need(branches, "review request contains no branch ranges")
    return State(file=file, main=main, branches=branches)


def query_prs(numbers):
    if not numbers:
        return {}
    fields = "\n".join(f"pr_{number}: pullRequest(number: {number}) {{ number state headRefName headRepositoryOwner {{ login }} mergeCommit {{ oid }} title url }}" for number in numbers)
    query = "query BatchPaseoPullRequests($owner: String!, $name: String!) { repository(owner: $owner, name: $name) {" + fields + "\n} }"
    jq = '.data.repository | to_entries[] | .value | select(. != null) | [.number,.state,.headRefName,(.headRepositoryOwner.login // ""),(.mergeCommit.oid // ""),.title,.url] | join("\\u001f")'
    rows = command(ROOT, "gh", ["api", "graphql", "-f", "query=" + query, "-f", "owner=getpaseo", "-f", "name=paseo", "--jq", jq]).stdout.rstrip("\n")
    found = {}
    for row in filter(None, rows.split("\n")):
        number, state, branch, owner, merge, title, url = (row.split("\x1f") + [""] * 7)[:7]
        need(number in numbers and number not in found, f"GitHub returned unexpected or duplicate PR #{number}")
        need(state and branch, f"invalid metadata returned for getpaseo/paseo PR #{number}")
        found[number] = State(number=number, state=state, branch=branch, owner=owner, merge=merge, title=title, url=url)
    for number in numbers:
        need(number in found, f"GitHub returned no metadata for getpaseo/paseo PR #{number}")
    return found


def source_branch(name):
    need(check("check-ref-format", "--branch", name), f"invalid branch: {name}")
    need(name not in ("main", "rw-base", "rw-main", "chore/build-paseo"), f"reserved branch cannot be added: {name}")
    local, remote = (tip(ROOT, prefix + name) for prefix in ("refs/heads/", "refs/remotes/origin/"))
    need(local, f"missing local branch: {name}")
    need(remote, f"missing origin branch: {name} (run git fetch origin)")
    need(local == remote, f"{name} differs from origin/{name}; push or synchronize it first")


def metadata(line, key, branch):
    matches = re.findall(r"#\s*" + key + r":([0-9a-f]{40})(?:\s|$)", line)
    count = len(re.findall(r"#\s*" + key + ":", line))
    error = "duplicate" if count > 1 else "malformed" if key + ":" in line else "missing"
    need(len(matches) == count == 1, f"{error} {key} metadata for {branch}")
    return matches[0]


def set_metadata(line, key, value):
    return re.sub(r"(#\s*" + key + r":)[0-9a-f]{40}", lambda match: match[1] + value, line, count=1)


def set_pr(line, number):
    return re.sub(r"(#\s*PR\s*#)[1-9][0-9]*", lambda match: match[1] + number, line, count=1) if re.search(r"#\s*PR\s*#[1-9][0-9]*", line) else line.replace(" # reviewed-main:", f" # PR #{number} # reviewed-main:", 1)


def entry(name, line, index, reviewed_main, reviewed_head, **fields):
    values = dict(dependencies=[], pr=None, removed=False, added=False, forced=False, reused="")
    values.update(fields)
    return State(name=name, line=line, index=index, reviewed_main=reviewed_main, reviewed_head=reviewed_head, **values)


def evaluate(context):
    opt, entries, lines, prs = context.opt, context.entries, context.lines, context.prs
    seen_prs = set()
    for raw in context.original.removesuffix("\n").split("\n"):
        name = raw.split("#")[0].strip()
        if not name:
            lines.append(raw)
            continue
        need(check("check-ref-format", "--branch", name), f"invalid branch in manifest: {name}")
        need(name not in entries, f"duplicate branch in manifest: {name}")
        reviewed_main, reviewed_head = (metadata(raw, key, name) for key in ("reviewed-main", "reviewed-head"))
        need(check("cat-file", "-e", reviewed_main + "^{commit}"), f"reviewed-main commit for {name} does not exist: {reviewed_main}")
        need(contains(ROOT, reviewed_main, context.main), f"reviewed-main {reviewed_main} for {name} is not an ancestor of main")
        line, match = raw, PR.search(raw)
        number = match[1] if match else ""
        if name in opt.updates:
            replacement = prs[opt.updates[name]]
            need(replacement.state == "OPEN" and replacement.owner == "dwyanewang" and replacement.branch == name, f"replacement PR #{replacement.number} must be open and belong to dwyanewang/{name}")
            source_branch(name)
            print(f"Updating {name}: PR #{number or 'none'} -> #{replacement.number}.")
            number, line = replacement.number, set_pr(line, replacement.number)
        pr = prs.get(number)
        if number:
            need(number not in seen_prs, f"duplicate PR in manifest: #{number}")
            seen_prs.add(number)
            need(pr.owner == "dwyanewang" and pr.branch == name, f"PR #{number} does not belong to dwyanewang/{name}; use --update-pr explicitly")
            if pr.state == "MERGED":
                need(pr.merge, f"merged PR #{number} has no merge commit")
                if contains(ROOT, pr.merge, context.main):
                    context.automatic.add(name)
                    print(f"Removing {name}: upstream PR #{number} is merged into main.")
                    continue
                need(opt.frozen, f"PR #{number} is merged but main does not contain {pr.merge}; sync main first")
                print(f"Keeping {name}: PR #{number} merged after this run snapshot.")
        dependencies = re.search(r"#\s*depends-on:([^#\s]+)", line)
        entries[name] = entry(name, line, len(lines), reviewed_main, reviewed_head, pr=pr,
                              dependencies=list(filter(None, dependencies[1].split(","))) if dependencies else [], removed=name in opt.removals)
        lines.append(line)
    for name in opt.updates:
        need(name in entries, f"cannot update PR for unlisted branch: {name}")
    for name in opt.removals:
        need(name in entries or name in context.automatic, f"cannot remove branch not present in manifest: {name}")
        print(f"Removing {name}: semantic review found the feature absorbed upstream.")
    for kind, value in opt.additions:
        pr = prs[value] if kind == "pr" else None
        name = pr.branch if pr else value
        if pr:
            need(pr.state == "OPEN", f"PR #{value} is {pr.state}; only open PRs can be added")
            need(pr.owner == "dwyanewang", f"PR #{value} is owned by {pr.owner}, expected dwyanewang")
        source_branch(name)
        need(name not in opt.removals, f"{name} cannot be added and removed in the same invocation")
        if name in entries:
            existing = entries[name]
            if pr:
                need(not existing.pr or existing.pr.number == value, f"{name} is already mapped to PR #{existing.pr.number if existing.pr else ''}")
                existing.pr, existing.line = pr, set_pr(existing.line, value)
            print(f"Keeping {name}: branch is already listed.")
            continue
        reviewed_main, head = git(ROOT, "merge-base", "main", name), tip(ROOT, name)
        line = f"{name} # {'PR #' + value if pr else 'Temporary personal overlay'} # reviewed-main:{reviewed_main} # reviewed-head:{head}"
        entries[name] = entry(name, line, len(lines), reviewed_main, head, pr=pr, added=True)
        lines.append(line)
        print(f"Adding {name}{' from upstream PR #' + value if pr else ' as temporary personal overlay'}.")
    context.ordered = list(entries.values())
    for item in context.ordered:
        if item.removed:
            continue
        for dependency in item.dependencies:
            need(dependency != item.name, f"{item.name} cannot depend on itself")
            if dependency in opt.removals or dependency in context.automatic:
                item.forced = True
            else:
                need(dependency in entries, f"{item.name} depends on missing manifest branch {dependency}")
                need(entries[dependency].index < item.index, f"{dependency} must appear before dependent branch {item.name}")


def cache_key(context, item):
    return digest(f"branch\t{item.name}\t{item.start}\t{context.main}\t{item.reviewed_head}\t{item.head}\npr\t{item.pr.number if item.pr else 'none'}\nrules\t{context.rules_hash}\n")


def select_reviews(context):
    for item in context.ordered:
        item.head = tip(ROOT, item.name)
        need(item.head, f"missing local branch: {item.name}")
        item.start = git(ROOT, "merge-base", "main", item.name) if item.added else item.reviewed_main
        if not (item.added or item.forced or item.removed or item.reviewed_main != context.main or item.reviewed_head != item.head):
            continue
        context.pending.append(item)
        key = cache_key(context, item)
        record, evidence = (context.cache_dir / (key + suffix) for suffix in (".env", ".evidence"))
        if not item.forced and record.is_file() and has_text(evidence):
            fields = text(record).strip().split()
            if len(fields) == 2 and fields[0] in ("keep", "remove") and SHA.fullmatch(fields[1]) and digest(text(evidence)) == fields[1]:
                item.reused = fields[0]
        if item.reused:
            stage(f"manifest:review-reuse branch={item.name} decision={item.reused}")
        else:
            context.reviews.append(item)
    for items in (context.pending, context.reviews):
        items.sort(key=lambda item: item.name)


def verify_tips(context, frozen=True):
    opt = context.opt
    if opt.accepted_main:
        need(SHA.fullmatch(opt.accepted_main) and context.main == opt.accepted_main == tip(ROOT, "refs/heads/main"), "--accept-main-review must equal current main; main moved during semantic review")
        for name, head in opt.heads.items():
            need(SHA.fullmatch(head) and tip(ROOT, "refs/heads/" + name) == head, f"{name} moved during semantic review: expected {head}, current {tip(ROOT, name)}")
    if frozen and opt.frozen:
        heads = [("rw-base", context.base)] + [(item.name, item.head) for item in context.ordered if not item.removed]
        frozen_inputs(ROOT, opt.frozen, [(name, head) for name, head in heads if head])
        need(tip(ROOT, "refs/heads/rw-base") == context.base, "rw-base moved during manifest evaluation")
        for item in context.ordered:
            need(tip(ROOT, item.name) == item.head, f"{item.name} moved during manifest evaluation")


def configure_acceptance(context):
    opt = context.opt
    need(not opt.heads or opt.accepted_main, "--accept-branch-head requires --accept-main-review")
    need(not (opt.record and (opt.accepted_main or opt.accepted_request or opt.heads)), "--record-review-result cannot be combined with acceptance coordinates")
    need(not (opt.accepted_request and (opt.accepted_main or opt.heads)), "--accept-review-request cannot be combined with explicit review coordinates")
    context.request = load_request(opt.record[0] if opt.record else opt.accepted_request) if opt.record or opt.accepted_request else None
    if context.request:
        opt.accepted_main = context.request.main
        opt.heads = {name: row[5] for name, row in context.request.branches.items()}
    verify_tips(context, frozen=False)


def review_acceptance(context):
    opt = context.opt
    if not opt.accepted_main:
        return
    for item in context.pending:
        need(opt.heads.get(item.name) == item.head, f"accepted review is missing the expected current head for {item.name}")
        if context.request:
            row = context.request.branches.get(item.name, [])
            need(len(row) > 2 and row[2] == item.start, f"main review range for {item.name} changed after the request was created")
            need(row[4] == item.reviewed_head, f"branch review range for {item.name} changed after the request was created")
        if item.reused:
            need((item.reused == "remove") == item.removed, f"cached {item.reused} conclusion for {item.name} requires matching --remove-branch")
    for name in opt.heads:
        need(any(item.name == name for item in context.pending) or name in opt.removals, f"accepted review includes a branch that is no longer pending: {name}")


def mergeability(context):
    parent = Path(tempfile.mkdtemp(prefix="paseo-rw-main-mergeability."))
    candidate = parent / "worktree"
    env = {key: value for kind in ("AUTHOR", "COMMITTER") for key, value in
           ((f"GIT_{kind}_NAME", "build-paseo-mergeability"), (f"GIT_{kind}_EMAIL", "build-paseo-mergeability@localhost"))}
    env["GIT_MERGE_AUTOEDIT"] = "no"
    kept = [item for item in context.ordered if not item.removed]
    try:
        git(ROOT, "worktree", "add", "--detach", candidate, "rw-base")
        steps = []
        if not contains(candidate, context.main, "HEAD"):
            steps.append(("--ff-only" if contains(candidate, "HEAD", context.main) else "--no-ff", "main", "rw-base + main"))
        steps.extend(("--no-ff", item.name, "overlay " + item.name) for item in kept)
        for mode, ref, label in steps:
            print(f"Mergeability preflight: checking {label}...")
            result = command(candidate, "git", ["-c", "core.hooksPath=/dev/null", "-c", "rerere.enabled=false", "-c", "rerere.autoupdate=false", "merge", "--no-verify", mode, "--no-edit", ref], env=env, allow_failure=True)
            if not result.returncode:
                continue
            print(f"rw-main mergeability preflight failed while merging {label}.\n  Conflicting files:\n" + git(candidate, "diff", "--name-only", "--diff-filter=U"), file=sys.stderr)
            records = list(filter(None, git(candidate, "ls-files", "-u").split("\n")))
            supported = bool(records)
            for record in records:
                mode, blob = record.split()[:2]
                file = record.split("\t")[1]
                supported = supported and mode != "160000" and (file.endswith(".patch") or b"\0" not in command(candidate, "git", ["cat-file", "blob", blob], input=b"").stdout)
            need(supported, f"Unsupported conflict in {label}; repair the source before semantic review continues.")
            print("Supported text conflict diagnosed; semantic review continues and rebuild will provide the resolution operation.", file=sys.stderr)
            return
        print(f"Mergeability preflight: PASS ({len(kept)} overlays).")
    finally:
        command(ROOT, "git", ["worktree", "remove", "--force", candidate], allow_failure=True)
        shutil.rmtree(parent, ignore_errors=True)


def report(context):
    print("\nSemantic review required before rebuilding rw-main.")
    for item in context.reviews:
        base = git(ROOT, "merge-base", "main", item.name)
        print(f"\n{item.name}\n  Main review:   {item.start}..{context.main}\n  Branch review: {item.reviewed_head}..{item.head}")
        if item.pr:
            print(f"  PR #{item.pr.number} [{item.pr.state}] {item.pr.title}\n  {item.pr.url}")
        print("  Upstream commits to review:\n" + ("    (none; compare the branch feature directly with current main)" if item.start == context.main else git(ROOT, "log", "--reverse", "--format=    %H %s", "--name-only", item.start + "..main")))
        if item.reviewed_head != item.head:
            print("  Branch changes since its last reviewed head:")
            if check("cat-file", "-e", item.reviewed_head + "^{commit}"):
                print(git(ROOT, "log", "--left-right", "--format=    %m %H %s", item.reviewed_head + "..." + item.head))
                print(git(ROOT, "diff", "--stat", item.reviewed_head + ".." + item.head))
                if contains(ROOT, context.main, item.head):
                    print("  Range-diff against the previously reviewed feature:")
                    result = command(ROOT, "git", ["range-diff", "--no-dual-color", item.reviewed_main + ".." + item.reviewed_head, context.main + ".." + item.head], allow_failure=True)
                    print(result.stdout or f"    unavailable: {result.stderr}")
                else:
                    print(f"  Range-diff: unavailable until {context.main} is an ancestor of the branch head.")
            else:
                print("    Previous head is unavailable locally; inspect the full feature diff below.")
        cherry = git(ROOT, "cherry", "main", item.name).split("\n")
        feature_paths = list(filter(None, git(ROOT, "diff", "--name-only", base + ".." + item.name).split("\n")))
        upstream_paths = set(git(ROOT, "diff", "--name-only", item.start + "..main").split("\n"))
        overlaps = [file for file in feature_paths if file in upstream_paths]
        print(f"  Feature evidence: unique commits={sum(row.startswith('+') for row in cherry)}, patch-equivalent commits={sum(row.startswith('-') for row in cherry)}, overlapping paths={len(overlaps)}")
        print(git(ROOT, "log", "--reverse", "--format=    %h %s", "main.." + item.name))
        for label, paths in (("Feature paths", feature_paths), ("Overlapping paths", overlaps)):
            if label == "Feature paths" or paths:
                print(f"  {label}:\n" + "\n".join("    " + file for file in paths))
    print("\nReview every per-branch main/head range above. Path and patch matches only prioritize inspection.\nAfter review, accept only the frozen request printed below, plus any --remove-branch decisions.")


def write_manifest(context):
    opt = context.opt
    for item in context.ordered:
        if item.removed:
            continue
        if opt.accepted_main:
            item.line = set_metadata(set_metadata(item.line, "reviewed-main", context.main), "reviewed-head", item.head)
            if item.forced:
                retained = [name for name in item.dependencies if name not in opt.removals and name not in context.automatic]
                item.line = re.sub(r"(#\s*depends-on:)[^#\s]+", lambda match: match[1] + ",".join(retained), item.line, count=1) if retained else re.sub(r"\s*#\s*depends-on:[^#\s]+", "", item.line, count=1)
        context.lines[item.index] = item.line
        if item.reused:
            print(f"Reusing reviewed {item.reused} conclusion for {item.name} in this run.")
    dropped = {item.index for item in context.ordered if item.removed}
    proposed = "\n".join(line for index, line in enumerate(context.lines) if index not in dropped) + "\n"
    verify_tips(context)
    if proposed == context.original:
        print("rw-main branch manifest is already up to date.")
        return 0
    temporary = Path(tempfile.gettempdir()) / f"paseo-manifest-{os.getpid()}"
    atomic_write(temporary, proposed)
    try:
        print(command(ROOT, "diff", ["--unified", "--label", MANIFEST, "--label", MANIFEST + " (proposed)", MANIFEST, temporary], allow_failure=True).stdout)
    finally:
        temporary.unlink(missing_ok=True)
    if opt.dry:
        print("Dry run complete; manifest was not changed.")
        return 0
    verify_tips(context)
    atomic_write(ROOT / MANIFEST, proposed, (ROOT / MANIFEST).stat().st_mode & 0o777)
    print(f"Updated {MANIFEST}. Review and commit it before rebuilding rw-main.")
    return 0


def synchronize(opt):
    original, main, base = text(ROOT / MANIFEST), tip(ROOT, "refs/heads/main"), tip(ROOT, "refs/heads/rw-base")
    need(main, "missing local branch: main")
    branch = git(ROOT, "symbolic-ref", "--quiet", "--short", "HEAD")
    need(opt.dry or (not git(ROOT, "status", "--porcelain") and branch == "chore/build-paseo"), "current worktree is not clean or apply mode must run on chore/build-paseo")
    need(command(ROOT, "bash", ["-c", "command -v gh"], allow_failure=True).returncode == 0, "GitHub CLI (gh) is required")
    if opt.frozen:
        need(SHA.fullmatch(opt.frozen), "invalid frozen main", 2)
        frozen_inputs(ROOT, opt.frozen)
    context = State(opt=opt, original=original, main=main, base=base, lines=[], entries={}, ordered=[],
                    automatic=set(), pending=[], reviews=[])
    configure_acceptance(context)
    numbers = set(PR.findall(original)) | {value for kind, value in opt.additions if kind == "pr"}
    for name, number in opt.updates.items():
        need(name not in opt.removals, f"{name} cannot be updated and removed together")
        numbers.add(number)
    stage("manifest:graphql:start")
    context.prs = query_prs(numbers)
    stage("manifest:graphql:end")
    evaluate(context)
    context.cache_dir = (ROOT / (os.environ.get("PASEO_REVIEW_CACHE_DIR") or git(ROOT, "rev-parse", "--git-path", "paseo-review-cache"))).resolve()
    context.rules_hash = digest("absorbed-by-main:v3;full-semantic-review;uncertain-keeps;dependency-and-integration-independent")
    select_reviews(context)
    if opt.record:
        _, name, decision, evidence = opt.record
        item = next((item for item in context.pending if item.name == name), None)
        row = context.request.branches.get(name)
        need(item and row, f"review result branch is not pending: {name}")
        need(row[2] == item.start, f"main review range changed for {name}")
        need(row[4] == item.reviewed_head, f"branch review range changed for {name}")
        need(has_text(evidence), "review evidence must be a non-empty file")
        verify_tips(context)
        key, content = cache_key(context, item), text(evidence)
        atomic_write(context.cache_dir / (key + ".evidence"), content, 0o400)
        atomic_write(context.cache_dir / (key + ".env"), f"{decision} {digest(content)}\n")
        stage(f"manifest:review-record branch={name} decision={decision}")
        print(f"Recorded reusable review result for {name} ({decision}).")
        return 0
    review_acceptance(context)
    verify_tips(context)
    if opt.mergeability and (context.reviews or opt.accepted_main or opt.removals or context.automatic):
        stage("manifest:mergeability:start")
        mergeability(context)
        stage("manifest:mergeability:end")
    if context.pending and not opt.accepted_main:
        content = f"paseo-rw-main-review-request\t1\nmain\t{main}\n" + "".join(f"branch\t{item.name}\t{item.start}\t{main}\t{item.reviewed_head}\t{item.head}\n" for item in context.pending)
        destination = (ROOT / git(ROOT, "rev-parse", "--git-path", "paseo-review-requests") / (digest(content) + ".tsv")).resolve()
        atomic_write(destination, content, 0o400)
        if context.reviews:
            report(context)
        else:
            print("All pending branch conclusions were reused; accept the complete frozen request to update the manifest.")
        verify_tips(context)
        print(f"PASEO_REVIEW_REQUEST_FILE={destination}\nAccept the frozen coordinates with --accept-review-request {destination}.")
        return 3
    return write_manifest(context)


sys.exit(run_control("sync-rw-main-branches", lambda: synchronize(opt) if (opt := options(sys.argv[1:])) else 0))
