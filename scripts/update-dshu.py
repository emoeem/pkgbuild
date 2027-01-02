#!/usr/bin/env python3
"""Pin the newest DSHU (deepseek-harness-uncensored) release into the repository.

The package repacks upstream's prebuilt x86_64 .deb, so an update is a pkgver
bump plus a checksum. Both come from the GitHub release itself, never typed by
hand:

  * releases are scanned newest-first and the first non-draft one whose tag is
    `v<digits dotted>` AND that publishes `DSHU-<version>-linux-x64.deb` wins;
  * the checksum is the asset's GitHub-computed `digest` field (the release
    page publishes no SHA256SUMS); an asset without it is an error, not an
    update;
  * a newer version bumps pkgver/pkgrel and pins the checksum in PKGBUILD and
    .SRCINFO together (pkgver is embedded in the asset name, so source and
    noextract move with it);
  * the same version with a different checksum is an error: silently repinning
    a published tag would make one version mean two different artifacts;
  * transient API failures are retried with backoff; a persistent failure
    exits 2 so the workflow's notify job reports it.

Note: the AUR package of the same name wraps this upstream too but lags it;
this updater deliberately tracks the release feed, not AUR.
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

REPOSITORY = "Water-Run/deepseek-harness-uncensored"
RELEASES_URL = f"https://api.github.com/repos/{REPOSITORY}/releases?per_page=30"
PKGNAME = "deepseek-harness-uncensored-bin"
PKGBUILD_PATH = Path(f"packages/{PKGNAME}/PKGBUILD")
SRCINFO_PATH = Path(f"packages/{PKGNAME}/.SRCINFO")
ASSET_NAME = "DSHU-{version}-linux-x64.deb"
SOURCE_NAME = f"{PKGNAME}-{{version}}-x86_64.deb"
# v2026.12.31.0, v2026.12.16.2 ... any dotted run of digits. Kept general on
# purpose: upstream ships calendar-dated tags with a build suffix, and a
# stricter grammar would skip a new shape and report "already current".
TAG_RE = re.compile(r"^v(\d+(?:\.\d+)+)$")
DIGEST_RE = re.compile(r"^sha256:([0-9a-f]{64})$")
TRANSIENT_HTTP_STATUS = frozenset({408, 429, 500, 502, 503, 504})
FETCH_ATTEMPTS = 4
FETCH_BACKOFF_SECONDS = (5, 15, 30)
MAX_RETRY_AFTER_SECONDS = 60


def request_headers() -> dict[str, str]:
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


def fetch_bytes(url: str) -> bytes:
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        request = urllib.request.Request(url, headers=request_headers())
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.read()
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as exc:
            if attempt == FETCH_ATTEMPTS or not transient_error(exc):
                raise
            delay = retry_delay(exc, attempt)
            print(
                f"{PKGNAME} updater: {exc}; retrying in {delay}s "
                f"(attempt {attempt}/{FETCH_ATTEMPTS})",
                file=sys.stderr,
            )
            time.sleep(delay)
    raise AssertionError("unreachable: the last attempt always re-raises")


def version_tuple(value: str) -> tuple[int, ...]:
    """2026.12.31.0 -> (2026, 12, 31, 0); pads to equal length on compare."""
    match = TAG_RE.match(value if value.startswith("v") else f"v{value}")
    if not match:
        raise ValueError(f"unsupported version {value!r}; expected dotted digits")
    return tuple(int(part) for part in match.group(1).split("."))


def compare_versions(left: str, right: str) -> int:
    a, b = version_tuple(left), version_tuple(right)
    width = max(len(a), len(b))
    a += (0,) * (width - len(a))
    b += (0,) * (width - len(b))
    return (a > b) - (a < b)


def asset_digest(asset: dict) -> str:
    digest = asset.get("digest")
    if not isinstance(digest, str) or not DIGEST_RE.match(digest):
        raise ValueError(
            f"asset {asset.get('name')!r} has no sha256 digest GitHub can vouch for"
        )
    return DIGEST_RE.match(digest).group(1)


def find_release(releases: list) -> tuple[str, str]:
    """Newest non-draft release that ships the x86_64 .deb -> (version, sha256)."""
    for release in releases:
        if release.get("draft"):
            continue
        tag = release.get("tag_name")
        if not isinstance(tag, str) or not TAG_RE.match(tag):
            continue
        version = tag[1:]
        asset_name = ASSET_NAME.format(version=version)
        asset = next(
            (
                item
                for item in release.get("assets") or []
                if isinstance(item, dict) and item.get("name") == asset_name
            ),
            None,
        )
        if asset is None:
            continue
        if asset.get("state") is not None and asset.get("state") != "uploaded":
            raise ValueError(f"release asset {asset_name} is in state {asset.get('state')!r}")
        return version, asset_digest(asset)
    raise ValueError(f"no release of {REPOSITORY} publishes {ASSET_NAME.format(version='<ver>')}")


def current_values(pkgbuild: str) -> tuple[str, str, str]:
    def one(pattern: str, label: str) -> str:
        matches = re.findall(pattern, pkgbuild, re.MULTILINE)
        if len(matches) != 1:
            raise ValueError(f"expected exactly one {label} in PKGBUILD, got {len(matches)}")
        return matches[0]

    pkgver = one(r"^pkgver=([^\s#]+)", "pkgver")
    pkgrel = one(r"^pkgrel=([0-9]+(?:\.[0-9]+)?)", "pkgrel")
    sha256 = one(r"^sha256sums=\('([0-9a-f]{64})'\)$", "sha256sums")
    return pkgver, pkgrel, sha256


def replace_once(text: str, pattern: str, replacement: str, label: str) -> str:
    updated, count = re.subn(pattern, replacement, text, flags=re.MULTILINE)
    if count != 1:
        raise ValueError(f"expected exactly one {label} to update, got {count}")
    return updated


def update_files(root: Path, version: str, checksum: str) -> bool:
    pkgbuild_path = root / PKGBUILD_PATH
    srcinfo_path = root / SRCINFO_PATH
    pkgbuild = pkgbuild_path.read_text(encoding="utf-8")
    srcinfo = srcinfo_path.read_text(encoding="utf-8")

    current_pkgver, _, current_checksum = current_values(pkgbuild)
    cmp = compare_versions(version, current_pkgver)
    if cmp < 0:
        print(f"{PKGNAME} {version} is older than the pinned {current_pkgver}; no change")
        return False
    if cmp == 0:
        if current_checksum != checksum:
            raise ValueError(
                f"{PKGNAME} {version} is pinned with {current_checksum}, but the "
                f"release now publishes {checksum}; refusing to silently repin a published tag"
            )
        print(f"{PKGNAME} is already current: {current_pkgver} ({current_checksum})")
        return False

    source_name = SOURCE_NAME.format(version=version)
    source_line = (
        f"{source_name}::https://github.com/{REPOSITORY}/releases/download/"
        f"v{version}/{ASSET_NAME.format(version=version)}"
    )
    updated_pkgbuild = pkgbuild
    for pattern, replacement, label in (
        (r"^pkgver=.*$", f"pkgver={version}", "pkgver"),
        (r"^pkgrel=.*$", "pkgrel=1", "pkgrel"),
        (r"^sha256sums=\('[^']*'\)$", f"sha256sums=('{checksum}')", "sha256sums"),
    ):
        updated_pkgbuild = replace_once(updated_pkgbuild, pattern, replacement, label)

    updated_srcinfo = srcinfo
    for pattern, replacement, label in (
        (r"^\tpkgver = .*$", f"\tpkgver = {version}", ".SRCINFO pkgver"),
        (r"^\tpkgrel = .*$", "\tpkgrel = 1", ".SRCINFO pkgrel"),
        (r"^\tnoextract = .*$", f"\tnoextract = {source_name}", ".SRCINFO noextract"),
        (r"^\tsource = .*$", f"\tsource = {source_line}", ".SRCINFO source"),
        (r"^\tsha256sums = .*$", f"\tsha256sums = {checksum}", ".SRCINFO sha256sums"),
    ):
        updated_srcinfo = replace_once(updated_srcinfo, pattern, replacement, label)

    if updated_pkgbuild == pkgbuild and updated_srcinfo == srcinfo:
        print(f"{PKGNAME} is already current: {current_pkgver}")
        return False
    pkgbuild_path.write_text(updated_pkgbuild, encoding="utf-8")
    srcinfo_path.write_text(updated_srcinfo, encoding="utf-8")
    print(f"prepared {PKGNAME} update: {current_pkgver} -> {version} ({checksum})")
    return True


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--apply", action="store_true", help="write PKGBUILD and .SRCINFO")
    parser.add_argument("--releases-url", default=RELEASES_URL, help=argparse.SUPPRESS)
    args = parser.parse_args()

    releases = json.loads(fetch_bytes(args.releases_url))
    if not isinstance(releases, list):
        raise ValueError("unexpected GitHub API response: releases is not a list")
    version, checksum = find_release(releases)
    print(f"validated {PKGNAME} release: v{version} sha256:{checksum}")
    if args.apply:
        update_files(args.root, version, checksum)
    else:
        print("dry run; pass --apply to update the package")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, urllib.error.URLError, json.JSONDecodeError) as exc:
        print(f"{PKGNAME} updater: {exc}", file=sys.stderr)
        raise SystemExit(2)

