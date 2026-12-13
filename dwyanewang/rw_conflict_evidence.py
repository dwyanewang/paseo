"""Frozen parent evidence and reviewed conflict resolution shared by both branches."""
import os
import re
import sys
from pathlib import Path
from lifecycle import atomic_write, command, git, main, need, object_hash, prefixed, read_state, stage, tip, write_state


def index_entries(root):
    entries = []
    for record in git(root, "ls-files", "-u", "-z").split("\0"):
        if not record:
            continue
        metadata, file = record.split("\t", 1)
        fields = metadata.split()
        need(len(fields) == 3 and fields[2] in ["1", "2", "3"], "malformed conflict index entry")
        entries.append(dict(mode=fields[0], blob=fields[1], stage=int(fields[2]), file=file))
    return entries


def supported_conflict(root):
    entries = index_entries(root)
    return bool(entries) and all(entry["mode"] != "160000" and (entry["file"].endswith(".patch") or b"\0" not in command(root, "git", ["cat-file", "blob", entry["blob"]], input=b"").stdout) for entry in entries)


def patch_sections(root, blob):
    sections, target, in_hunk = {}, None, False
    for line in git(root, "cat-file", "blob", blob).splitlines():
        if line.startswith("diff --git "):
            target = line[line.rfind(" b/") + 3:]
            sections.setdefault(target, set())
            in_hunk = False
        elif line.startswith("@@"):
            in_hunk = True
        elif target and in_hunk and line.startswith(("+", "-")) and not line.startswith(("+++ ", "--- ")):
            sections[target].add(line)
    return sections


def snapshot_entries(snapshot):
    if "conflict_index_records" in snapshot:
        return [dict(mode=mode, blob=blob, stage=int(number), file=file) for mode, blob, number, file in (record.split("\t", 3) for record in snapshot["conflict_index_records"])]
    return [dict(file=file, stage=number, blob=snapshot[f"conflict_stage{number}_blobs"][index], mode=snapshot[f"conflict_stage{number}_modes"][index]) for index, file in enumerate(snapshot["conflict_paths"]) for number in [1, 2, 3] if snapshot[f"conflict_stage{number}_blobs"][index]]


def validate_patch_union(root, snapshot, tree):
    entries = snapshot_entries(snapshot)
    for file in (file for file in snapshot["conflict_paths"] if file.endswith(".patch")):
        sides = {entry["stage"]: entry for entry in entries if entry["file"] == file}
        if 1 in sides or not {2, 3} <= sides.keys():
            continue
        blob = tip(root, f"{tree}:{file}")
        need(blob, f"resolved conflict drops add/add patch file: {file}")
        resolved = patch_sections(root, blob)
        for number in [2, 3]:
            required = patch_sections(root, sides[number]["blob"])
            need(required, f"cannot identify diff targets in conflict stage {number} for {file}")
            for target, changes in required.items():
                need(target in resolved, f"conflict resolution for {file} drops patch target from stage {number}: {target}")
                for change in changes:
                    need(change in resolved[target], f"conflict resolution for {file} drops patch change from stage {number} target {target}: {change}")


def snapshot_conflict(operation, phase, index, source, control, kind):
    root, directory = operation["operation_worktree"], operation["directory"]
    ours, cherry = tip(root, "HEAD"), tip(root, "CHERRY_PICK_HEAD")
    theirs, tree = cherry or tip(root, "MERGE_HEAD"), tip(root, "AUTO_MERGE^{tree}")
    need(theirs and tree, "supported conflict is missing AUTO_MERGE tree")
    entries = index_entries(root)
    paths = list(dict.fromkeys(entry["file"] for entry in entries))
    snapshot = prefixed("conflict_", version=1, phase=phase, index=index, ours=ours, theirs=theirs, source=source, auto_tree=tree, paths=paths)
    if kind == "main":
        for file in ["resolved-tree", "conflict-review-accepted.env"]:
            (directory / file).unlink(missing_ok=True)
        snapshot["conflict_index_records"] = [f"{entry['mode']}\t{entry['blob']}\t{entry['stage']}\t{entry['file']}" for entry in entries]
    else:
        base = command(root, "git", ["merge-base", ours, theirs], allow_failure=True).stdout.strip().splitlines()
        snapshot["conflict_base"] = tip(root, f"{cherry}^1") if cherry else (base[0] if base else "none")
        statuses = {record[3:]: record[:2] for record in git(root, "status", "--porcelain=v1", "-z", "--untracked-files=no").split("\0") if record}
        snapshot["conflict_statuses"] = [statuses.get(file, "??") for file in paths]
        for number in [1, 2, 3]:
            for plural, field in [("modes", "mode"), ("blobs", "blob")]:
                snapshot[f"conflict_stage{number}_{plural}"] = [next((entry[field] for entry in entries if entry["file"] == file and entry["stage"] == number), "") for file in paths]
        records = [f"{entry['stage']}\t{entry['file']}\t{target}" for entry in entries if entry["file"].endswith(".patch") for target in sorted(patch_sections(root, entry["blob"]), key=os.fsencode)]
        write_state(directory / "conflict-patch-targets.env", dict(conflict_patch_targets_version=1, conflict_patch_target_records=records))
    write_state(directory / "conflict.env", snapshot)
    atomic_write(directory / "conflict-ls-files-u.txt", git(root, "ls-files", "-u") + "\n")
    start = operation["operation_base_before"] if phase == "sync" else source
    review = ["# Replace tree TODO with git write-tree and every explanation TODO with reviewed evidence. Keep every generated row.", "resolution-tree\tTODO\tTODO"]
    for file in paths:
        review.append(f"parents\t{file}\t{ours}\t{theirs}\tTODO")
        review.extend(f"upstream\t{file}\t{commit}\tTODO" for commit in git(root, "log", "--follow", "--format=%H", f"{start}..{operation['operation_main']}", "--", file).splitlines())
    atomic_write(directory / "conflict-review.tsv", "\n".join(review) + "\n")
    atomic_write(directory / "conflict-review-required.tsv", "\n".join("\t".join(row.split("\t")[:3]) for row in review[2:]) + "\n")
    command(root, "git", ["-c", "rerere.enabled=true", "-c", "rerere.autoupdate=false", "rerere"], allow_failure=True)
    if kind == "main":
        record_recurrence(operation, snapshot, control)
    return snapshot


def record_recurrence(operation, snapshot, control):
    phase, index, paths = snapshot["conflict_phase"], snapshot["conflict_index"], snapshot["conflict_paths"]
    matched = int(git(operation["operation_worktree"], "-c", "rerere.enabled=true", "rerere", "remaining") == "")
    if matched:
        print("rerere restored file contents; review and stage them before continuing.")
    write_state(operation["directory"] / "conflict-rerere.env", dict(conflict_rerere_matched=matched))
    stage(f"integration:rerere-match phase={phase} index={index}" if matched else f"integration:conflict phase={phase} index={index} paths={len(paths)}")
    label = "rw-base-sync" if phase == "sync" else operation["operation_branches"][index]
    history = (Path(control) / git(control, "rev-parse", "--git-path", "paseo-conflict-history")).resolve()
    for file in paths:
        count_file = history / (object_hash(control, f"{phase}\t{label}\t{file}\n") + ".count")
        previous = count_file.read_text().strip() if count_file.exists() else "0"
        count = (int(previous) if previous.isdigit() else 0) + 1
        atomic_write(count_file, f"{count}\n")
        with (history / "events.tsv").open("a") as output:
            output.write(f"{phase}\t{label}\t{file}\t{count}\t{matched}\n")
        stage(f"integration:conflict-history phase={phase} branch={label} count={count} rerere-match={matched}")
        if count >= 2:
            print(f"Maintenance suggestion: conflict for {label} ({file}) recurred {count} times; consider updating the source branch.", file=sys.stderr)


def auto_stage_patch_unions(operation):
    root = operation["operation_worktree"]
    snapshot = read_state(operation["directory"] / "conflict.env")
    entries = snapshot_entries(snapshot)
    for file in (file for file in snapshot["conflict_paths"] if file.endswith(".patch")):
        sides = {entry["stage"]: entry for entry in entries if entry["file"] == file}
        if 1 in sides or not {2, 3} <= sides.keys() or sides[2]["mode"] != sides[3]["mode"]:
            continue
        left, right = (patch_sections(root, sides[number]["blob"]) for number in [2, 3])
        if not left or not right or left.keys() & right.keys():
            continue
        target = Path(root) / file
        target.write_text(git(root, "cat-file", "blob", sides[2]["blob"]) + "\n\n" + git(root, "cat-file", "blob", sides[3]["blob"]) + "\n")
        target.chmod(0o755 if sides[2]["mode"] == "100755" else 0o644)
        git(root, "add", "--", file)
        print(f"Auto-staged disjoint add/add patch union: {file} ({len(left) + len(right)} targets).")


def validate_review(operation, snapshot, tree):
    root, directory = operation["operation_worktree"], operation["directory"]
    file = directory / "conflict-review.tsv"
    need(file.is_file(), "conflict review record is missing")
    source = file.read_text()
    rows = [line.split("\t") for line in source.splitlines() if line and not line.startswith("#")]
    trees = [row for row in rows if row[0] == "resolution-tree"]
    need(len(trees) == 1 and len(trees[0]) == 3 and re.fullmatch(r"[0-9a-f]{40}", trees[0][1]) and all(len(row) >= (3 if row[0] == "resolution-tree" else 4) and row[-1].strip() not in ["", "TODO"] for row in rows), "every conflict review row requires a non-empty explanation")
    need(trees[0][1] == tree, f"conflict review was recorded for staged tree {trees[0][1]}, current tree is {tree}")
    for required in (directory / "conflict-review-required.tsv").read_text().splitlines():
        need(required + "\t" in source, f"conflict review is missing required evidence: {required}")
    for file in snapshot["conflict_paths"]:
        need(f"parents\t{file}\t{snapshot['conflict_ours']}\t{snapshot['conflict_theirs']}\t" in source, f"conflict review is missing the double-parent explanation for {file}")
    for file in git(root, "diff-tree", "--no-commit-id", "--name-only", "-r", snapshot["conflict_auto_tree"], tree).splitlines():
        need(file in snapshot["conflict_paths"], f"conflict resolution modified non-conflict path: {file}")
    validate_patch_union(root, snapshot, tree)


def accept_review(operation, snapshot, tree):
    write_state(operation["directory"] / "conflict-review-accepted.env", dict(accepted_conflict_ours=snapshot["conflict_ours"], accepted_conflict_theirs=snapshot["conflict_theirs"], accepted_resolved_tree=tree, accepted_review_hash=object_hash(operation["operation_worktree"], (operation["directory"] / "conflict-review.tsv").read_bytes())), 0o400)


def validate_conflict(operation, kind):
    root, directory = operation["operation_worktree"], operation["directory"]
    snapshot = read_state(directory / "conflict.env")
    need(snapshot.get("conflict_version") == "1", "unsupported conflict snapshot version")
    need(tip(root, "HEAD") == snapshot["conflict_ours"], "operation HEAD was changed manually")
    need(tip(root, "CHERRY_PICK_HEAD" if snapshot["conflict_phase"] == "replay" else "MERGE_HEAD") == snapshot["conflict_theirs"], "operation merge state or other parent changed")
    need(git(root, "diff", "--name-only", "--diff-filter=U") == "", "conflict index is not fully resolved")
    need(git(root, "diff", "--name-only") == "", "conflict resolution has unstaged changes")
    need(git(root, "ls-files", "--others", "--exclude-standard") == "", "conflict resolution has untracked files")
    tree = git(root, "write-tree")
    validate_review(operation, snapshot, tree)
    if kind == "main" and read_state(directory / "conflict-rerere.env").get("conflict_rerere_matched") == "1":
        git(root, "-c", "rerere.enabled=true", "rerere", "forget", "--", *snapshot["conflict_paths"])
        git(root, "read-tree", "--reset", "-u", tree)
        need(git(root, "write-tree") == tree, "failed to restore the reviewed resolution before recording rerere")
    git(root, "-c", "rerere.enabled=true", "-c", "rerere.autoupdate=false", "rerere")
    if kind == "main":
        atomic_write(directory / "resolved-tree", tree + "\n")
        accept_review(operation, snapshot, tree)
    return snapshot


if __name__ == "__main__":
    def execute():
        action, root, *args = sys.argv[1:]
        if action == "text":
            need(b"\0" not in command(root, "git", ["cat-file", "blob", args[0]], input=b"").stdout, "unsupported binary blob")
        elif action == "upstream":
            print(git(root, "log", "--follow", "--format=%H", args[0] + ".." + args[1], "--", args[2]))
        elif action == "targets":
            print("\n".join(sorted(patch_sections(root, args[0]), key=os.fsencode)))
        elif action == "changes":
            target, in_hunk = None, False
            for line in git(root, "cat-file", "blob", args[0]).splitlines():
                if line.startswith("diff --git "):
                    target, in_hunk = line[line.rfind(" b/") + 3:], False
                elif line.startswith("@@"):
                    in_hunk = True
                elif target == args[1] and in_hunk and line.startswith(("+", "-")) and not line.startswith(("+++ ", "--- ")):
                    print(line)
        elif action == "validate-patch":
            entries = []
            for line in Path(args[0]).read_text().splitlines():
                metadata, file = line.split("\t", 1)
                mode, blob, number = metadata.split()
                entries.append(f"{mode}\t{blob}\t{number}\t{file}")
            validate_patch_union(root, dict(conflict_index_records=entries, conflict_paths=list(dict.fromkeys(record.split("\t", 3)[3] for record in entries))), args[1])
        else:
            need(False, "unknown conflict evidence operation")
    sys.exit(main("rw-conflict-evidence", execute))
