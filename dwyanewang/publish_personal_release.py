"""Publish the two verified client artifacts from one build, including on retry."""
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

from personal_release_notes import git, previous_release, release_notes


def check(condition, message):
    if not condition:
        raise ValueError(message)


def api(path, method="GET", data=None):
    uploading = isinstance(data, Path)
    host = "uploads.github.com" if uploading else "api.github.com"
    url = f"https://{host}/repos/{os.environ['GITHUB_REPOSITORY']}{path}"
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "Paseo-personal-release"}
    if uploading:
        headers["Content-Type"] = "application/octet-stream"
        headers["Content-Length"] = str(data.stat().st_size)
        data = data.open("rb")
    elif data is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(data).encode()
    try:
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        request.add_unredirected_header("Authorization", "Bearer " + os.environ["GH_TOKEN"])
        with urllib.request.urlopen(request, timeout=180) as response:
            return json.loads(response.read() or b"null")
    except urllib.error.HTTPError as error:
        if method == "GET" and error.code == 404:
            return None
        raise
    finally:
        if uploading:
            data.close()


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def packages(directory, product):
    files = {}
    version = None
    for target, pattern in [("android-arm64", "Paseo-{}-arm64-v8a.apk"),
                            ("windows-x64", "Paseo-Setup-{}-x64.zip")]:
        [folder] = directory.glob(f"paseo-{target}-*")
        match = re.fullmatch(r"paseo-" + target + r"-(\d+\.\d+\.\d+(?:-[a-zA-Z0-9.-]+)?)-([a-f0-9]{7,40})", folder.name)
        check(match and product.startswith(match[2]), f"Wrong product in {folder.name}")
        version = version or match[1]
        check(version == match[1], "Client versions differ")
        path = folder / pattern.format(version)
        checksum = digest(path)
        check((folder / "SHA256SUMS.txt").read_text().strip() == f"{checksum}  ./{path.name}",
              f"Checksum mismatch for {path.name}")
        files[path] = checksum
    sums = directory / "SHA256SUMS.txt"
    sums.write_bytes("".join(f"{value}  {path.name}\n" for path, value in files.items()).encode())
    files[sums] = digest(sums)
    return version, files


def publish(directory, product, upstream, manifest, reviewed=None):
    check(all(re.fullmatch("[a-f0-9]{40}", sha) for sha in (product, upstream)), "Invalid pinned commit")
    version, files = packages(directory, product)
    number = int(os.environ["GITHUB_RUN_NUMBER"])
    tag = f"personal-v{version}-build.{number}"
    repo = "https://github.com/" + os.environ["GITHUB_REPOSITORY"]
    run = f"{repo}/actions/runs/{int(os.environ['GITHUB_RUN_ID'])}"
    title = f"Paseo {version} · Personal Build #{number}"
    ref = api(f"/git/ref/tags/{tag}")
    check(not ref or ref["object"]["sha"] == product, f"Tag {tag} points to another commit")
    release = api(f"/releases/tags/{tag}")
    if not release:
        # Drafts can be absent from the by-tag endpoint, even for the author.
        release = next((r for r in api("/releases?per_page=100") if r["tag_name"] == tag), None)
    if not release:
        previous = previous_release(api, number)
        notes = release_notes(repo, number, run, product, upstream, manifest.read_text(encoding="utf8"),
                              previous, reviewed)
        release = api("/releases", "POST", dict(tag_name=tag, target_commitish=product, name=title,
                                               body=notes, draft=True, prerelease=False))
    check(release["target_commitish"] == product and run in release["body"], "Release belongs to another request")
    path = f"/releases/{release['id']}"
    expected = {file.name: "sha256:" + checksum for file, checksum in files.items()}
    if release["draft"]:
        for file in files:
            asset = next((a for a in release["assets"] if a["name"] == file.name), None)
            if asset and asset.get("digest") == expected[file.name]:
                continue
            if asset:
                api(f"/releases/assets/{asset['id']}", "DELETE")
            print(f"Uploading {file.name}", flush=True)
            api(f"{path}/assets?name={file.name}", "POST", file)
    assets = api(path + "/assets")
    check({a["name"]: a.get("digest") for a in assets} == expected, "Release asset verification failed")
    if release["draft"]:
        release = api(path, "PATCH", dict(draft=False, make_latest="legacy"))
    check(not release["draft"] and api(f"/git/ref/tags/{tag}")["object"]["sha"] == product,
          "Published tag does not match the product")
    print(release["html_url"])
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as output:
            print(f"[Release {tag}]({release['html_url']})\n", file=output)
            for asset in assets:
                print(f"- [{asset['name']}]({asset['browser_download_url']})", file=output)


if __name__ == "__main__":
    check(git("rev-parse", "HEAD") == os.environ["GITHUB_SHA"], "Unpinned build request")
    metadata = json.loads(git("log", "-1", "--format=%b"))
    publish(Path(sys.argv[1]), git("rev-parse", "HEAD^2"), metadata["main"],
            Path("dwyanewang/rw-main-branches.txt"), metadata.get("release_notes"))
