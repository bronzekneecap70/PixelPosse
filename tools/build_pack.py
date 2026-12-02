"""Build the Pixel Posse pack.

Reads apps.json, finds the newest release of each app, downloads its .exe,
checks it against the app's own .sha256 file, and writes to dist/:

  - one .exe per app
  - PixelPosse-All.zip (every .exe, a short read-me and the SHA-256 list)
  - SHA256SUMS.txt (every file in the release)
  - release-notes.md

It then writes "publish", "tag" and "title" to $GITHUB_OUTPUT. If no app has a
new version since the last pack and the run is not forced, publish=false.

Uses only the Python standard library. GITHUB_TOKEN is optional (it only
raises the API rate limit; all app repos are public).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
API = "https://api.github.com"
ZIP_NAME = "PixelPosse-All.zip"
ZIP_FOLDER = "PixelPosse"
MARKER = re.compile(r"<!-- pack-versions: (.*?) -->")
# Fixed time stamp for the files inside the zip, so the same .exe files
# always give the same zip.
ZIP_TIME = (2026, 1, 1, 0, 0, 0)


def request(url: str, accept: str = "application/vnd.github+json") -> urllib.request.Request:
    req = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": "pixel-posse-pack"})
    token = os.environ.get("GITHUB_TOKEN")
    if token and url.startswith(API):
        req.add_unredirected_header("Authorization", f"Bearer {token}")
    return req


def get_json(url: str) -> dict | None:
    try:
        with urllib.request.urlopen(request(url), timeout=60) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return None
        raise


def download(url: str, target: Path) -> None:
    sha = hashlib.sha256()
    with urllib.request.urlopen(request(url, "application/octet-stream"), timeout=600) as resp, open(target, "wb") as out:
        while chunk := resp.read(1 << 20):
            out.write(chunk)
            sha.update(chunk)


def sha256_of(path: Path) -> str:
    sha = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            sha.update(chunk)
    return sha.hexdigest()


def read_text(url: str) -> str:
    with urllib.request.urlopen(request(url, "application/octet-stream"), timeout=60) as resp:
        return resp.read().decode("utf-8", "replace")


def latest_release(owner: str, repo: str) -> dict:
    rel = get_json(f"{API}/repos/{owner}/{repo}/releases/latest")
    if rel is None:
        sys.exit(f"{owner}/{repo} has no published release.")
    return rel


def find_asset(release: dict, name: str) -> dict | None:
    return next((a for a in release.get("assets", []) if a["name"].lower() == name.lower()), None)


def last_pack_versions(this_repo: str) -> str | None:
    rel = get_json(f"{API}/repos/{this_repo}/releases/latest")
    if rel is None:
        return None
    match = MARKER.search(rel.get("body") or "")
    return match.group(1) if match else None


def free_tag(this_repo: str, base: str) -> str:
    tag, n = base, 1
    while get_json(f"{API}/repos/{this_repo}/releases/tags/{tag}") is not None:
        n += 1
        tag = f"{base}.{n}"
    return tag


def write_outputs(**values: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    for key, value in values.items():
        print(f"{key}={value}")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            for key, value in values.items():
                f.write(f"{key}={value}\n")


def main() -> None:
    config = json.loads((ROOT / "apps.json").read_text(encoding="utf-8"))
    owner = config["owner"]
    apps = config["apps"]
    this_repo = os.environ.get("GITHUB_REPOSITORY", f"{owner}/PixelPosse")
    force = os.environ.get("FORCE", "").lower() == "true"

    # 1. Newest release of each app.
    found = []
    for app in apps:
        rel = latest_release(owner, app["repo"])
        exe = find_asset(rel, app["exe"])
        if exe is None:
            sys.exit(f"{app['name']} {rel['tag_name']} has no {app['exe']}.")
        found.append((app, rel, exe))
        print(f"{app['name']}: {rel['tag_name']}")

    versions = ";".join(f"{app['id']}={rel['tag_name']}" for app, rel, _ in found)
    previous = last_pack_versions(this_repo)
    if previous == versions and not force:
        print("No app has a new version since the last pack. Nothing to publish.")
        write_outputs(publish="false")
        return
    changed = set()
    if previous:
        old = dict(item.split("=", 1) for item in previous.split(";") if "=" in item)
        changed = {app["id"] for app, rel, _ in found if old.get(app["id"]) != rel["tag_name"]}

    # 2. Download and check each .exe.
    DIST.mkdir(exist_ok=True)
    rows = []
    for app, rel, exe in found:
        target = DIST / app["exe"]
        print(f"Download {app['exe']} ({exe['size'] / 1e6:.1f} MB)")
        download(exe["browser_download_url"], target)
        if target.stat().st_size != exe["size"]:
            sys.exit(f"{app['exe']}: size does not match the release.")
        digest = sha256_of(target)
        sums = find_asset(rel, app["exe"] + ".sha256")
        if sums is not None:
            expected = read_text(sums["browser_download_url"]).split()[0].strip().lower()
            if expected != digest:
                sys.exit(f"{app['exe']}: SHA-256 does not match the app's own .sha256 file.")
        rows.append((app, rel, digest))

    # 3. The zip: one folder with every .exe, a read-me and the SHA-256 list.
    exe_sums = "".join(f"{digest}  {app['exe']}\n" for app, _, digest in rows)
    readme = (
        "THE PIXEL POSSE\r\n"
        "===============\r\n\r\n"
        f"{len(rows)} free helpers for Windows 10 and 11. No install: double-click a program to start it.\r\n\r\n"
        + "".join(f"{app['exe']:<26}{app['name']} {rel['tag_name']}\r\n" for app, rel, _ in rows)
        + "\r\nWindows SmartScreen may say \"Windows protected your PC\" the first time.\r\n"
        "Click \"More info\", then \"Run anyway\".\r\n\r\n"
        f"Home page: https://github.com/{this_repo}\r\n"
    )
    zip_path = DIST / ZIP_NAME
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        def add(name: str, data: bytes | None = None, source: Path | None = None) -> None:
            info = zipfile.ZipInfo(f"{ZIP_FOLDER}/{name}", ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            if source is not None:
                with open(source, "rb") as src, zf.open(info, "w") as dst:
                    while chunk := src.read(1 << 20):
                        dst.write(chunk)
            else:
                zf.writestr(info, data or b"")

        add("READ ME FIRST.txt", readme.encode("utf-8"))
        add("SHA256SUMS.txt", exe_sums.replace("\n", "\r\n").encode("utf-8"))
        for app, _, _ in rows:
            add(app["exe"], source=DIST / app["exe"])

    zip_digest = sha256_of(zip_path)
    (DIST / "SHA256SUMS.txt").write_text(exe_sums + f"{zip_digest}  {ZIP_NAME}\n", encoding="utf-8")

    # 4. Release notes.
    today = dt.datetime.now(dt.timezone.utc).date()
    tag = free_tag(this_repo, f"pack-{today:%Y.%m.%d}")
    lines = [
        "The whole Pixel Posse in one download. Pick **PixelPosse-All.zip** for every program, "
        "or one `.exe` below for a single program.",
        "",
        "| Program | Version | File | SHA-256 |",
        "|---|---|---|---|",
    ]
    for app, rel, digest in rows:
        new = " 🆕" if app["id"] in changed else ""
        lines.append(
            f"| {app['name']} | [{rel['tag_name']}]({rel['html_url']}){new} | `{app['exe']}` | `{digest}` |"
        )
    lines += [
        f"| **All {len(rows)}** | | `{ZIP_NAME}` | `{zip_digest}` |",
        "",
        "Windows 10 or 11, 64-bit. No install. If SmartScreen stops a program, click **More info**, then **Run anyway**.",
        "",
        "Check a file in PowerShell: `Get-FileHash .\\<file> -Algorithm SHA256`. "
        "The result must match the list above (also in `SHA256SUMS.txt`).",
        "",
        f"<!-- pack-versions: {versions} -->",
        "",
    ]
    (DIST / "release-notes.md").write_text("\n".join(lines), encoding="utf-8")
    write_outputs(publish="true", tag=tag, title=f"Pixel Posse pack {today:%Y-%m-%d}")


if __name__ == "__main__":
    main()
