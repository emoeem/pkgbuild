#!/usr/bin/env python3
"""Pick the newest reF1nd release and safely bump sing-box-ebpf.

跟踪的是 **alpha 线**，不是 stable：Android 端 NetProxy 用
`.github/resources.json` 的 `tagPattern: ^v[0-9].*-reF1nd$` 取「所有 reF1nd tag 里
sort -V 最大的那个」，于是常常拿到 v1.15.0-alpha.N 这种 stable 通道还没发布的版本。
本包要和它复用同一套 config，就必须跟同一条线，否则两边内核的 eBPF 字段对不上。

数据源是 **sing-box-releases** 仓库的 release（不是 sing-box 源码仓库的 tag）：
本包打包的是那里的预编译产物，所以「有 tag」不等于「有包可打」——只有 release
已经挂上目标 asset 时才值得升级。asset 的 sha256 直接取 GitHub 给的 `digest`
字段，绝不从 checksum 文件里爬。

以前这里读 sing-box-releases 的 stable-build-info.json，那条线永远落后
（2026-12 时 stable 停在 1.14.6，alpha 已到 1.15.0-alpha.16），于是每 6 小时都
判定「已是最新」，永远不会升到 NetProxy 在用的版本。改成看 release 列表后
两条线都能覆盖：stable 只是 version_key 更小的候选。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

RELEASES_REPO = "reF1nd/sing-box-releases"
RELEASES_API = f"https://api.github.com/repos/{RELEASES_REPO}/releases"
SOURCE_REPO = "https://github.com/reF1nd/sing-box.git"
RAW_SOURCE = "https://raw.githubusercontent.com/reF1nd/sing-box"
API_SOURCE = "https://api.github.com/repos/reF1nd/sing-box/contents/protocol/ebpf"

# 与 NetProxy 的 .github/resources.json 保持同一个正则：它决定「哪些 release 算发布」。
# 允许 1.15.0-alpha.16-reF1nd 这种带预发布后缀的，也允许 1.14.6-reF1nd。
TAG_PATTERN = re.compile(r"^v[0-9].*-reF1nd$")
# 版本号本身不带 `-reF1nd`（那是 tag 的通道后缀，由 TAG_PATTERN 负责）：
# PKGBUILD 的 _tag 带它，current_values() 剥掉它之后交给这里比较。
VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-(.+))?$")
# 通道后缀：只有带它的 tag 才算 reF1nd 的发布。
CHANNEL_SUFFIX = "-reF1nd"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
CHECKSUM_RE = re.compile(r"^[0-9a-f]{64}$")

# 本包只打包这一个资产：x86-64-v3 + glibc 动态链接。musl 变体额外带 with_musl
# 标签、与本机 ABI 不符；非 v3 变体留给不支持 AVX2 的机器，本仓库不覆盖。
ASSET_SUFFIX = "-linux-amd64v3-glibc.tar.gz"
# release body 的表格里固定写着一行 `| sing-box Commit | [<sha>](...) |`，
# 那是本次构建实际用的源码 commit，比 tag 更能锁死产物身份。
# body 里的形态是 `| sing-box Commit | [\`<sha>\`](https://...) |`，sha 外面还套了反引号。
COMMIT_IN_BODY = re.compile(r"sing-box Commit\s*\|\s*\[\s*`?([0-9a-f]{40})`?\s*\]")


# HTTP statuses worth retrying on a scheduled poll; anything else (404 on a
# vanished release, 401 on a bad token) is a real problem and must page us.
TRANSIENT_HTTP_STATUS = frozenset({408, 429, 500, 502, 503, 504})
FETCH_ATTEMPTS = 3
FETCH_BACKOFF_SECONDS = (5, 15)
MAX_RETRY_AFTER_SECONDS = 60


def request_headers() -> dict[str, str]:
    """Build the request headers, authenticating whenever a token is present.

    Anonymous GitHub API calls share a 60-requests-per-hour quota per IP; the
    scheduled poll exhausted it on 2026-11-24 and the run died with
    "HTTP Error 403: rate limit exceeded" (run 45295926066). The token is
    optional so the script still runs locally without one.
    """
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "emoeem-pkgbuild-updater",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def transient_error(exc: Exception) -> bool:
    """True for failures a retry can plausibly fix; HTTPError is a URLError."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in TRANSIENT_HTTP_STATUS
    return isinstance(exc, (urllib.error.URLError, TimeoutError))


def retry_delay(exc: Exception, attempt: int) -> int:
    delay = FETCH_BACKOFF_SECONDS[attempt - 1]
    headers = getattr(exc, "headers", None)
    if isinstance(exc, urllib.error.HTTPError) and headers is not None:
        try:
            delay = max(delay, int(headers.get("Retry-After", "")))
        except (TypeError, ValueError):
            pass
    return min(delay, MAX_RETRY_AFTER_SECONDS)


def _fetch(url: str, read):
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        request = urllib.request.Request(url, headers=request_headers())
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return read(response)
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as exc:
            if attempt == FETCH_ATTEMPTS or not transient_error(exc):
                raise
            delay = retry_delay(exc, attempt)
            print(
                f"sing-box-ebpf updater: {exc}; retrying in {delay}s",
                file=sys.stderr,
            )
            time.sleep(delay)
    raise AssertionError("unreachable")


def fetch_json(url: str):
    return _fetch(url, json.load)


def fetch_text(url: str) -> str:
    return _fetch(url, lambda response: response.read().decode("utf-8"))


def version_tuple(version: str) -> tuple[int, int, int]:
    """三段数字版本，供调用方做「是否退步」的粗判。"""
    version = version.removesuffix(CHANNEL_SUFFIX)
    match = VERSION_RE.fullmatch(version)
    if not match:
        raise ValueError(f"unsupported reF1nd release version: {version!r}")
    return tuple(map(int, match.group(1, 2, 3)))


def _prerelease_rank(suffix: str | None) -> tuple:
    """让 alpha < beta < rc < 无后缀（正式版），同段内按数字比大小。

    `sort -V` 对 `1.15.0-alpha.9` / `1.15.0-alpha.16` 已经能排对；这里额外保证
    「正式版高于同号预发布」，否则 1.15.0 会被 1.15.0-alpha.16 压住。
    """
    if not suffix:
        return (3,)
    name, _, number = suffix.partition(".")
    rank = {"alpha": 0, "beta": 1, "rc": 2}.get(name.lower(), 2)
    return (rank, int(number)) if number.isdigit() else (rank, 0)


def version_key(version: str) -> tuple:
    """完整排序键：三段数字 + 预发布次序。"""
    version = version.removesuffix(CHANNEL_SUFFIX)
    match = VERSION_RE.fullmatch(version)
    if not match:
        raise ValueError(f"unsupported reF1nd release version: {version!r}")
    return (*version_tuple(version), _prerelease_rank(match.group(4)))


def current_values(pkgbuild: str) -> tuple[str, str, str, str]:
    def one(pattern: str, label: str) -> str:
        matches = re.findall(pattern, pkgbuild, re.MULTILINE)
        if len(matches) != 1:
            raise ValueError(f"expected exactly one {label} in PKGBUILD, got {len(matches)}")
        return matches[0]

    tag = one(r"^_tag=([^#\s]+)", "_tag")
    commit = one(r'^_commit=([0-9a-f]{40})', "_commit")
    pkgver = one(r'^pkgver=([^#\s]+)', "pkgver")
    return tag, commit, pkgver, tag.removeprefix("v").removesuffix("-reF1nd")


def tag_to_pkgver(tag: str) -> str:
    """v1.15.0-alpha.16-reF1nd -> 1.15.0.alpha.16.ref1nd（pacman 认点分，alpha 排得进）。"""
    version = tag.removeprefix("v").removesuffix("-reF1nd")
    return version.replace("-", ".") + ".ref1nd"


def asset_name(tag: str) -> str:
    """本包要的那个资产文件名（上游资产名不带 tag 的前导 `v`）。"""
    return f"sing-box-{tag.removeprefix('v')}{ASSET_SUFFIX}"


def asset_url(tag: str) -> str:
    return f"https://github.com/{RELEASES_REPO}/releases/download/{tag}/{asset_name(tag)}"


def fetch_releases(api: str = RELEASES_API) -> list[dict]:
    """拉全量 release（分页）。stable 与 alpha 都在同一个列表里，靠 version_key 区分。"""
    releases: list[dict] = []
    page = 1
    while True:
        batch = fetch_json(f"{api}?per_page=100&page={page}")
        if not isinstance(batch, list):
            raise ValueError(f"unexpected releases payload for page {page}")
        if not batch:
            break
        releases.extend(entry for entry in batch if isinstance(entry, dict))
        if len(batch) < 100:
            break
        page += 1
    return releases


def publishable(release: dict) -> str | None:
    """release 的版本号（不含通道后缀）；不该参与比较的返回 None。

    draft 没有最终资产，prerelease 标志则不能用来过滤——reF1nd 把 alpha 线全部
    标成 prerelease，而那正是本包要跟的通道。判据只有 TAG_PATTERN。
    """
    if release.get("draft"):
        return None
    tag = release.get("tag_name") or ""
    if not TAG_PATTERN.fullmatch(tag):
        return None
    return tag.removeprefix("v").removesuffix(CHANNEL_SUFFIX)


def newest_release(releases: list[dict]) -> tuple[str, str]:
    """返回 (tag, version)。按 version_key 取最新，平局用 tag 字符串序保证稳定。

    注意不能直接取列表第一个：GitHub 按 published_at 排序，stable 通道补发一个
    1.14.x 就会排到 alpha 前面（实测 v1.15.0-alpha.16, alpha.15, 1.14.6,
    alpha.14, 1.14.4 就是这个顺序）。
    """
    candidates = []
    for release in releases:
        version = publishable(release)
        if version is None:
            continue
        try:
            candidates.append((version_key(version), release["tag_name"], version))
        except ValueError:
            continue
    if not candidates:
        raise ValueError("no reF1nd release matched the release pattern")
    _, tag, version = max(candidates)
    return tag, version


def pick_asset(release: dict) -> tuple[str, str]:
    """从 release 里取本包要的资产，返回 (下载 URL, sha256)。

    sha256 取 GitHub 自己算的 `digest` 字段。上游没有单独的 checksum 文件，
    而 `digest` 是资产上传后由 GitHub 计算的，比爬任何第三方校验更有权威性。
    """
    tag = release["tag_name"]
    wanted = asset_name(tag)
    by_name = {
        asset.get("name"): asset
        for asset in release.get("assets") or []
        if isinstance(asset, dict)
    }
    asset = by_name.get(wanted)
    if asset is None:
        known = ", ".join(sorted(name for name in by_name if name)) or "<none>"
        raise ValueError(f"{tag} has no {wanted} asset (assets: {known})")
    if asset.get("state") != "uploaded":
        raise ValueError(f"{tag}/{wanted} is not fully uploaded yet (state={asset.get('state')!r})")

    digest = asset.get("digest") or ""
    algorithm, _, value = digest.partition(":")
    if algorithm != "sha256":
        raise ValueError(f"{tag}/{wanted} has no sha256 digest (got {digest!r})")
    if not CHECKSUM_RE.fullmatch(value):
        raise ValueError(f"{tag}/{wanted} has a malformed sha256 digest {value!r}")

    url = asset.get("browser_download_url") or asset_url(tag)
    return url, value


def release_commit(release: dict) -> str:
    """release body 里写的 sing-box 源码 commit。"""
    match = COMMIT_IN_BODY.search(release.get("body") or "")
    if not match:
        raise ValueError(f"{release.get('tag_name')} does not name the sing-box commit it was built from")
    return match.group(1)


def validate_release(version: str, source_sha: str) -> None:
    """确认这个 commit 真的存在，且它的源码里有 eBPF 入站。

    打包的是别人的二进制，代码本身没法逐行看，但至少能确认「上游声明的 commit
    里确实有 with_ebpf 的注册代码」——否则就会打出一个名叫 ebpf 却没有 ebpf 的包。
    """
    version_tuple(version)
    if not SHA_RE.fullmatch(source_sha):
        raise ValueError(f"invalid source_sha for {version}: {source_sha!r}")
    tag = f"v{version}"

    include = fetch_text(f"{RAW_SOURCE}/{source_sha}/include/ebpf.go")
    option = fetch_text(f"{RAW_SOURCE}/{source_sha}/option/ebpf.go")
    if "with_ebpf" not in include or "protocol/ebpf" not in include:
        raise ValueError(f"{tag} is missing the expected with_ebpf inbound registration")
    if "EBPFInboundOptions" not in option:
        raise ValueError(f"{tag} is missing option/ebpf.go's EBPFInboundOptions")
    entries = fetch_json(f"{API_SOURCE}?ref={source_sha}")
    if not isinstance(entries, list) or not entries:
        raise ValueError(f"{tag} has no protocol/ebpf source directory")


def update_files(
    root: Path,
    tag: str,
    source_sha: str,
    version: str,
    url: str,
    checksum: str,
) -> bool:
    pkgbuild_path = root / "packages/sing-box-ebpf/PKGBUILD"
    srcinfo_path = root / "packages/sing-box-ebpf/.SRCINFO"
    pkgbuild = pkgbuild_path.read_text(encoding="utf-8")
    current_tag, current_sha, current_pkgver, current_version = current_values(pkgbuild)
    old_key = version_key(current_version)
    new_key = version_key(version)

    if new_key < old_key:
        print(f"release {version} is older than pinned {current_version}; no change")
        return False
    if new_key == old_key:
        # 同版本换资产 = 上游重传了产物。悄悄改 sha256 会让「这个 tag 的字节」
        # 变成两个不同的东西，必须人工确认后手动 pin。
        if current_sha != source_sha or current_tag != tag:
            raise ValueError("version matches PKGBUILD but tag/commit differs; refusing silent tag movement")
        if checksum not in pkgbuild:
            raise ValueError(
                f"{tag} still publishes {version} but with a different sha256 {checksum}; "
                "refusing to silently repin a published tag"
            )
        print(f"sing-box-ebpf is already current: {current_pkgver} ({current_sha})")
        return False

    pkgver = tag_to_pkgver(tag)
    replacements = [
        (r"(?m)^_tag=.*$", f"_tag={tag}"),
        (r"(?m)^_commit=[0-9a-f]{40}.*$", f"_commit={source_sha}   # release 里 Revision 字段，check() 会核对"),
        (r"(?m)^pkgver=.*$", f"pkgver={pkgver}"),
        (r"(?m)^pkgrel=.*$", "pkgrel=1"),
        (r"(?m)^source=\(.*\)$", f'source=("{url}")'),
        (r"(?m)^sha256sums=\(.*\)$", f"sha256sums=('{checksum}')"),
    ]
    updated = pkgbuild
    for pattern, replacement in replacements:
        updated, count = re.subn(pattern, replacement, updated)
        if count != 1:
            raise ValueError(f"expected one PKGBUILD match for {pattern!r}, got {count}")

    updated_srcinfo = srcinfo_path.read_text(encoding="utf-8")
    src_replacements = [
        (r"(?m)^\tpkgver = .*?$", f"\tpkgver = {pkgver}"),
        (r"(?m)^\tpkgrel = .*?$", "\tpkgrel = 1"),
        (r"(?m)^\tsource = .*?$", f"\tsource = {url}"),
        (r"(?m)^\tsha256sums = .*?$", f"\tsha256sums = {checksum}"),
    ]
    for pattern, replacement in src_replacements:
        updated_srcinfo, count = re.subn(pattern, replacement, updated_srcinfo)
        if count != 1:
            raise ValueError(f"expected one .SRCINFO match for {pattern!r}, got {count}")

    if updated == pkgbuild and updated_srcinfo == srcinfo_path.read_text(encoding="utf-8"):
        return False
    pkgbuild_path.write_text(updated, encoding="utf-8")
    srcinfo_path.write_text(updated_srcinfo, encoding="utf-8")
    print(f"prepared sing-box-ebpf update: {current_pkgver} -> {pkgver} ({tag}, {source_sha}, {checksum})")
    return True


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--apply", action="store_true", help="update PKGBUILD and .SRCINFO after validation")
    parser.add_argument(
        "--releases-url",
        default=RELEASES_API,
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args()

    # 1) 从 release 列表里挑最新（与 NetProxy 的 tagPattern + sort -V 同义）。
    releases = fetch_releases(args.releases_url)
    tag, version = newest_release(releases)
    print(f"newest reF1nd release: {tag} (of {len(releases)} published releases)")

    # 2) 版本没动就早退，省掉后面的 HTTP 探针。
    pkgbuild_path = args.root / "packages/sing-box-ebpf/PKGBUILD"
    current_tag, current_sha, current_pkgver, current_version = current_values(
        pkgbuild_path.read_text(encoding="utf-8")
    )
    if current_tag == tag:
        print(f"sing-box-ebpf is already current: {current_pkgver} ({current_sha})")
        return 0
    if version_key(version) < version_key(current_version):
        print(f"newest upstream release {tag} is older than pinned {current_tag}; no change")
        return 0

    # 3) 取资产与 digest，再确认上游声明的 commit 里真的有 eBPF 入站。
    release = next(item for item in releases if item.get("tag_name") == tag)
    url, checksum = pick_asset(release)
    source_sha = release_commit(release)
    print(f"{tag} -> {source_sha} ({url})")
    validate_release(version, source_sha)

    if args.apply:
        update_files(args.root, tag, source_sha, version, url, checksum)
    else:
        print(f"validated release: {version} ({tag}, {source_sha}, {checksum}); run with --apply to update")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, StopIteration, urllib.error.URLError, json.JSONDecodeError) as exc:
        print(f"sing-box-ebpf updater: {exc}", file=sys.stderr)
        raise SystemExit(2)
