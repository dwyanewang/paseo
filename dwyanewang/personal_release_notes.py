"""Describe changes since the preceding published personal build."""
import re
import subprocess
from itertools import zip_longest


PERSONAL_TAG = re.compile(r"personal-v([0-9][0-9A-Za-z.-]*)-build\.(\d+)")
UPSTREAM = "https://github.com/getpaseo/paseo"


def git(*args):
    return subprocess.check_output(["git", *args], encoding="utf8").strip()


def previous_release(api, number):
    # A rerun can appear after newer builds. Ignore drafts, unrelated tags and
    # the current release even if GitHub returns them first.
    page = 1
    candidates = {}
    while True:
        releases = api(f"/releases?per_page=100&page={page}")
        for release in releases:
            match = PERSONAL_TAG.fullmatch(release["tag_name"])
            if match and not release["draft"] and not release["prerelease"] and int(match[2]) < number:
                candidates[int(match[2])] = release
        if number - 1 in candidates or len(releases) < 100:
            break
        page += 1
    if not candidates:
        return None
    previous = candidates[max(candidates)]
    tag = previous["tag_name"]
    # An overlapping job can finish publishing after this job's checkout.
    ref = api(f"/git/ref/tags/{tag}")["object"]
    product = ref["sha"]
    if ref["type"] == "tag":
        product = git("rev-parse", "--verify", f"{product}^{{commit}}")
    return (tag, previous["html_url"], product)


def changes(*revisions):
    log = git("log", "--no-merges", "--format=%H %s", *revisions, "--", "packages", "plugins")
    return [line.split(" ", 1) for line in log.splitlines() if " " in line]


def changelog(product):
    path = "CHANGELOG.zh-CN.md"
    if not git("ls-tree", "--name-only", product, "--", path):
        return {}
    descriptions = {}
    for line in git("show", f"{product}:{path}").splitlines():
        if not line.startswith("- "):
            continue
        summary = line[2:].split("([#", 1)[0].strip()
        # A release headline can group unrelated work from dozens of PRs.
        if summary.startswith("**") or len(summary) > 200:
            continue
        for pr in re.findall(r"\[#(\d+)\]", line):
            descriptions.setdefault(pr, summary)
    return descriptions


def highlights(commits, repo, limit, descriptions=None):
    grouped = {}
    subjects = []
    seen = set()
    for sha, subject in commits:
        kind = re.match(r"^(\w+)(?:\(([^)]+)\))?!?:\s*", subject)
        category, scope = kind.groups() if kind else ("", "")
        if category in ("chore", "docs", "ci", "test", "style", "refactor", "build"):
            continue
        if scope in ("gpui", "ios", "website", "macos"):
            continue
        title = subject[kind.end():] if kind else subject
        pr = re.search(r" \(#(\d+)\)$", title)
        translated = descriptions.get(pr[1]) if descriptions and pr else None
        title = title[:pr.start()] if pr else title
        description = translated or re.sub(r"^\[[^]]+\]\s*", "", title)
        if re.search(r"\b(GPUI|iOS|macOS)\b", description, re.I) and not re.search(r"Windows|Android|Electron", description, re.I):
            continue
        if not description or description in seen:
            continue
        seen.add(description)
        link = f"[#{pr[1]}]({repo}/pull/{pr[1]})" if pr else f"[{sha[:9]}]({repo}/commit/{sha})"
        item = f"- {description[:220]} {link}"
        if translated:
            grouped.setdefault(category, []).append(item)
        else:
            subjects.append(item)
    localized = [item for row in zip_longest(*grouped.values()) for item in row if item]
    # Reserve space for recent changes since the latest upstream changelog.
    count = min(len(localized), limit - min(2, len(subjects)))
    return localized[:count] + subjects[:limit - count]


def automatic_summary(base, product, upstream, repo):
    sections = []
    upstream_changes = highlights(changes(upstream, f"^{base}"), UPSTREAM, 6, changelog(product))
    personal = highlights(changes(product, f"^{base}", f"^{upstream}"), repo, 4)
    if upstream_changes:
        sections.append("### 上游更新\n\n" + "\n".join(upstream_changes))
    if personal:
        sections.append("### 个人版更新\n\n" + "\n".join(personal))
    if not sections:
        files = git("diff", "--name-only", "--no-renames", base, product).splitlines()
        sections.append(f"本次更新涉及 {len(files)} 个文件，详见上方代码差异。")
    return "\n\n".join(sections)


def release_notes(repo, number, run, product, upstream, manifest, previous, reviewed=None):
    sections = []
    if previous:
        label, url, base = previous
        reference = f"[{label}]({url})"
        # Another pending build may have published after local review.
        summary = reviewed["body"] if reviewed and reviewed["base"] == label else None
        if git("rev-parse", f"{base}^{{tree}}") == git("rev-parse", f"{product}^{{tree}}"):
            sections.append(f"**重新打包** · 本次沿用 {reference} 的产品源码。")
            sections.append(summary or "已安装上一版的用户可以继续使用现有版本。")
        else:
            sections.append(f"**相比 {reference}** · [查看完整代码差异]({repo}/compare/{base}..{product})")
            sections.append(summary or automatic_summary(base, product, upstream, repo))
    else:
        sections.append("**首个个人发行版**")
        personal = highlights(changes(product, f"^{upstream}"), repo, 4)
        if personal:
            sections.append("### 个人版更新\n\n" + "\n".join(personal))
    branches = [line.split("#")[0].strip() for line in manifest.splitlines()]
    overlays = "、".join(f"`{name}`" for name in branches if name) or "无"
    sections.append(f"""<details>
<summary>构建信息与安装说明</summary>

- 上游基线 [{upstream[:9]}]({UPSTREAM}/commit/{upstream})
- 产品提交 [{product[:9]}]({repo}/commit/{product})
- 功能分支 {overlays}
- [构建记录 #{number}]({run})

Windows x64 请解压 ZIP 后运行 Paseo.exe。Android ARM64 请下载 APK，使用 Expo 模板调试证书签名。

下载 `SHA256SUMS.txt` 后可用 PowerShell 的 `Get-FileHash -Algorithm SHA256` 核对文件。

</details>""")
    return "\n\n".join(sections)
