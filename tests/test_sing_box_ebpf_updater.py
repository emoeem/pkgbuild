#!/usr/bin/env python3
"""Regression tests for the reF1nd release updater."""
from __future__ import annotations

import importlib.util
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "update_sing_box_ebpf", ROOT / "scripts/update-sing-box-ebpf.py"
)
assert SPEC and SPEC.loader
updater = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(updater)

COMMIT = "38dec1103d443182bcd5a28080ab9366df76761c"
CHECKSUM = "f07f62cae382cf2be08e23ed580fc31b76c1175738242292ab00c313fb38e1e0"


def make_release(tag: str, *, checksum: str = CHECKSUM, commit: str = COMMIT,
                 asset: bool = True, state: str = "uploaded",
                 digest: str | None = None, draft: bool = False) -> dict:
    """Build the minimal release payload the updater reads."""
    name = f"sing-box-{tag.removeprefix('v')}-linux-amd64v3-glibc.tar.gz"
    assets = []
    if asset:
        assets.append({
            "name": name,
            "state": state,
            "digest": digest if digest is not None else f"sha256:{checksum}",
            "size": 34611815,
            "browser_download_url": (
                "https://github.com/reF1nd/sing-box-releases/releases/download/"
                f"{tag}/{name}"
            ),
        })
    return {
        "tag_name": tag,
        "draft": draft,
        "prerelease": "alpha" in tag,
        "body": (
            "| Field | Value |\n|---|---|\n"
            f"| sing-box Commit | [`{commit}`](https://github.com/reF1nd/sing-box/commit/{commit}) |\n"
        ),
        "assets": assets,
    }


class RequestHeaderTests(unittest.TestCase):
    def test_bearer_token_is_sent_when_the_environment_has_one(self):
        with patch.dict(os.environ, {"GH_TOKEN": "token-value"}, clear=True):
            headers = updater.request_headers()
        self.assertEqual(headers["Authorization"], "Bearer token-value")
        self.assertEqual(headers["User-Agent"], "emoeem-pkgbuild-updater")

    def test_request_stays_anonymous_without_a_token(self):
        with patch.dict(os.environ, {}, clear=True):
            headers = updater.request_headers()
        self.assertNotIn("Authorization", headers)

    def test_non_transient_http_errors_are_not_retried(self):
        import io
        import urllib.error

        self.assertFalse(
            updater.transient_error(
                urllib.error.HTTPError(
                    "https://api.github.com/x", 403, "rate limit exceeded", {}, io.BytesIO(b"x")
                )
            )
        )
        self.assertTrue(
            updater.transient_error(
                urllib.error.HTTPError(
                    "https://api.github.com/x", 429, "slow down", {}, io.BytesIO(b"x")
                )
            )
        )


class VersionParsingTests(unittest.TestCase):
    """跟踪的是 reF1nd 的 alpha 线（与 NetProxy 对齐），不是 stable 通道。

    这条契约在 2026-12-03 改过一次：以前只认 `1.14.3-reF1nd` 这种三段式 stable，
    把 `1.15.0-alpha.11-reF1nd` 当「testing 通道」拒绝；结果是 stable 停在 1.14.6
    而 NetProxy 已经跑 1.15.0-alpha.15，两边内核版本对不上、配置无法复用。
    """

    def test_parses_stable_release(self):
        self.assertEqual(updater.version_tuple("1.14.3-reF1nd"), (1, 14, 3))

    def test_parses_alpha_release(self):
        self.assertEqual(updater.version_tuple("1.15.0-alpha.11-reF1nd"), (1, 15, 0))

    def test_rejects_empty_and_unparseable(self):
        # 裸版本号 "1.14.3" 是合法的：current_values() 会把 _tag 的 -reF1nd 剥掉，
        # 剥完就是这个形态，必须能参与比较。
        self.assertEqual(updater.version_tuple("1.14.3"), (1, 14, 3))
        for value in ("", "not-a-version", "v1.14.3", "1.15", "1.15.0.1"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                updater.version_tuple(value)

    def test_alpha_orders_before_release_and_after_older_alpha(self):
        self.assertLess(
            updater.version_key("1.15.0-alpha.9-reF1nd"),
            updater.version_key("1.15.0-alpha.15-reF1nd"),
        )
        self.assertLess(
            updater.version_key("1.15.0-alpha.15-reF1nd"),
            updater.version_key("1.15.0-alpha.16-reF1nd"),
        )
        # 正式版高于同号预发布，否则 1.15.0 会被 1.15.0-alpha.16 压住
        self.assertGreater(
            updater.version_key("1.15.0-reF1nd"),
            updater.version_key("1.15.0-alpha.16-reF1nd"),
        )
        self.assertGreater(
            updater.version_key("1.15.0-alpha.1-reF1nd"),
            updater.version_key("1.14.6-reF1nd"),
        )

    def test_tag_pattern_matches_only_ref1nd_releases(self):
        for tag in ("v1.15.0-alpha.16-reF1nd", "v1.14.6-reF1nd", "v1.9.0-reF1nd"):
            with self.subTest(tag=tag):
                self.assertTrue(updater.TAG_PATTERN.fullmatch(tag))
        for tag in ("v1.15.0-alpha.16", "1.15.0-reF1nd", "v1.15.0-reF1nd-rc1", "release-v1.15"):
            with self.subTest(tag=tag):
                self.assertIsNone(updater.TAG_PATTERN.fullmatch(tag))

    def test_tag_to_pkgver_is_pacman_ordered(self):
        self.assertEqual(updater.tag_to_pkgver("v1.15.0-alpha.16-reF1nd"), "1.15.0.alpha.16.ref1nd")
        self.assertEqual(updater.tag_to_pkgver("v1.14.6-reF1nd"), "1.14.6.ref1nd")

    def test_asset_name_drops_the_tag_v_prefix(self):
        """上游资产名是 sing-box-1.15.0-...，tag 却是 v1.15.0-...，少处理一个 v 就 404。"""
        self.assertEqual(
            updater.asset_name("v1.15.0-alpha.16-reF1nd"),
            "sing-box-1.15.0-alpha.16-reF1nd-linux-amd64v3-glibc.tar.gz",
        )


class ReleaseSelectionTests(unittest.TestCase):
    """挑选逻辑：按 version_key，不按 GitHub 的 published_at 顺序。"""

    def test_newest_release_picks_highest_alpha(self):
        releases = [
            make_release("v1.14.4-reF1nd"),
            make_release("v1.14.6-reF1nd"),
            make_release("v1.15.0-alpha.9-reF1nd"),
            make_release("v1.15.0-alpha.15-reF1nd"),
            make_release("v1.15.0-alpha.16-reF1nd"),
            make_release("v1.15.0-alpha.2-reF1nd"),
        ]
        self.assertEqual(
            updater.newest_release(releases),
            ("v1.15.0-alpha.16-reF1nd", "1.15.0-alpha.16"),
        )

    def test_newest_release_ignores_drafts_and_foreign_tags(self):
        releases = [
            make_release("v1.14.6-reF1nd"),
            make_release("v1.15.0-alpha.16-reF1nd", draft=True),
            make_release("v1.15.0-alpha.16"),
            {"tag_name": "nightly", "assets": []},
            {"tag_name": "release-v1.15", "assets": []},
        ]
        self.assertEqual(
            updater.newest_release(releases),
            ("v1.14.6-reF1nd", "1.14.6"),
        )

    def test_newest_release_survives_a_late_stable_republish(self):
        """stable 补发 1.14.x 会排到列表第一位（published_at 序），不能因此降级。"""
        releases = [
            make_release("v1.14.6-reF1nd"),
            make_release("v1.15.0-alpha.16-reF1nd"),
            make_release("v1.15.0-alpha.15-reF1nd"),
            make_release("v1.15.0-alpha.14-reF1nd"),
            make_release("v1.14.4-reF1nd"),
        ]
        self.assertEqual(updater.newest_release(releases)[0], "v1.15.0-alpha.16-reF1nd")

    def test_newest_release_needs_at_least_one_candidate(self):
        with self.assertRaises(ValueError):
            updater.newest_release([{"tag_name": "nightly", "assets": []}])


class AssetPickingTests(unittest.TestCase):
    """资产与 digest：只认 GitHub 给的 sha256 digest，不爬 checksum 文件。"""

    def test_picks_the_glibc_asset_and_its_digest(self):
        url, checksum = updater.pick_asset(make_release("v1.15.0-alpha.16-reF1nd"))
        self.assertEqual(checksum, CHECKSUM)
        self.assertTrue(url.endswith(
            "/v1.15.0-alpha.16-reF1nd/"
            "sing-box-1.15.0-alpha.16-reF1nd-linux-amd64v3-glibc.tar.gz"
        ))

    def test_missing_asset_is_fatal_not_silently_skipped(self):
        """release 还没挂上产物时必须失败：打出来的包会是空的。"""
        with self.assertRaisesRegex(ValueError, "has no .*amd64v3-glibc"):
            updater.pick_asset(make_release("v1.15.0-alpha.16-reF1nd", asset=False))

    def test_partially_uploaded_asset_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "not fully uploaded"):
            updater.pick_asset(make_release("v1.15.0-alpha.16-reF1nd", state="starter"))

    def test_asset_without_a_sha256_digest_is_rejected(self):
        for digest in ("", "md5:" + "a" * 32, "sha256:not-hex"):
            with self.subTest(digest=digest), self.assertRaises(ValueError):
                updater.pick_asset(make_release("v1.15.0-alpha.16-reF1nd", digest=digest))

    def test_release_commit_is_read_from_the_body_table(self):
        self.assertEqual(
            updater.release_commit(make_release("v1.15.0-alpha.16-reF1nd")), COMMIT
        )

    def test_release_without_a_commit_is_rejected(self):
        release = make_release("v1.15.0-alpha.16-reF1nd")
        release["body"] = "no table here"
        with self.assertRaises(ValueError):
            updater.release_commit(release)


class ValidationTests(unittest.TestCase):
    def test_checks_the_ebpf_capability_of_the_named_commit(self):
        with patch.object(updater, "fetch_text", side_effect=[
            "//go:build with_ebpf && linux\nimport \"protocol/ebpf\"",
            "type EBPFInboundOptions struct {}",
        ]), patch.object(updater, "fetch_json", return_value=[{"name": "inbound.go"}]):
            self.assertIsNone(updater.validate_release("1.15.0-alpha.16", COMMIT))

    def test_rejects_a_commit_without_the_inbound(self):
        with patch.object(updater, "fetch_text", side_effect=[
            "//go:build linux\nimport \"protocol/plain\"",
            "type Options struct {}",
        ]), patch.object(updater, "fetch_json", return_value=[{"name": "inbound.go"}]):
            with self.assertRaisesRegex(ValueError, "with_ebpf"):
                updater.validate_release("1.15.0-alpha.16", COMMIT)

    def test_rejects_a_malformed_commit(self):
        with self.assertRaises(ValueError):
            updater.validate_release("1.15.0-alpha.16", "not-a-sha")


class UpdateFilesTests(unittest.TestCase):
    def fixture(self, temporary: str) -> Path:
        root = Path(temporary)
        package = root / "packages/sing-box-ebpf"
        package.mkdir(parents=True)
        shutil.copy2(ROOT / "packages/sing-box-ebpf/PKGBUILD", package / "PKGBUILD")
        shutil.copy2(ROOT / "packages/sing-box-ebpf/.SRCINFO", package / ".SRCINFO")
        return root

    def test_rewrites_metadata_source_and_digest_together(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = self.fixture(temporary)
            package = root / "packages/sing-box-ebpf"
            current_tag, current_sha, _, current_version = updater.current_values(
                (package / "PKGBUILD").read_text()
            )
            major, minor, patch = updater.version_tuple(current_version + "-reF1nd")
            next_version = f"{major}.{minor}.{patch + 1}-reF1nd"
            next_tag = "v" + next_version
            next_pkgver = next_version.removesuffix("-reF1nd") + ".ref1nd"
            next_checksum = "b" * 64
            next_url = updater.asset_url(next_tag)

            changed = updater.update_files(
                root, next_tag, "a" * 40, next_version, next_url, next_checksum
            )
            self.assertTrue(changed)

            pkgbuild = (package / "PKGBUILD").read_text()
            srcinfo = (package / ".SRCINFO").read_text()
            self.assertIn("_tag=" + next_tag, pkgbuild)
            self.assertIn("_commit=" + "a" * 40, pkgbuild)
            self.assertIn("pkgver=" + next_pkgver, pkgbuild)
            self.assertIn("pkgrel=1", pkgbuild)
            self.assertIn(f'source=("{next_url}")', pkgbuild)
            self.assertIn(f"sha256sums=('{next_checksum}')", pkgbuild)
            self.assertIn("pkgver = " + next_pkgver, srcinfo)
            self.assertIn("pkgrel = 1", srcinfo)
            self.assertIn("\tsource = " + next_url, srcinfo)
            self.assertIn("\tsha256sums = " + next_checksum, srcinfo)

    def test_same_version_with_a_different_commit_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = self.fixture(temporary)
            package = root / "packages/sing-box-ebpf"
            _, _, _, current_version = updater.current_values(
                (package / "PKGBUILD").read_text()
            )
            with self.assertRaisesRegex(ValueError, "differs"):
                updater.update_files(
                    root, "v" + current_version + "-reF1nd", "a" * 40,
                    current_version + "-reF1nd", "https://example.invalid/x.tar.gz", CHECKSUM,
                )

    def test_same_version_with_a_rebuilt_asset_is_rejected(self):
        """同 tag 换 digest = 上游重传了产物；静默 repin 会让 tag 指代两个字节流。"""
        with tempfile.TemporaryDirectory() as temporary:
            root = self.fixture(temporary)
            package = root / "packages/sing-box-ebpf"
            current_tag, current_sha, _, current_version = updater.current_values(
                (package / "PKGBUILD").read_text()
            )
            with self.assertRaisesRegex(ValueError, "refusing to silently repin"):
                updater.update_files(
                    root, current_tag, current_sha, current_version + "-reF1nd",
                    updater.asset_url(current_tag), "c" * 64,
                )

    def test_current_pin_is_a_no_op(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = self.fixture(temporary)
            package = root / "packages/sing-box-ebpf"
            before = (package / "PKGBUILD").read_text()
            current_tag, current_sha, _, current_version = updater.current_values(before)
            current_checksum = re.search(
                r"^sha256sums=\('([0-9a-f]{64})'\)$", before, re.MULTILINE
            ).group(1)
            self.assertFalse(
                updater.update_files(
                    root, current_tag, current_sha, current_version + "-reF1nd",
                    updater.asset_url(current_tag), current_checksum,
                )
            )
            self.assertEqual((package / "PKGBUILD").read_text(), before)

    def test_an_older_release_never_downgrades_the_pin(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = self.fixture(temporary)
            package = root / "packages/sing-box-ebpf"
            before = (package / "PKGBUILD").read_text()
            self.assertFalse(
                updater.update_files(
                    root, "v1.14.6-reF1nd", "a" * 40, "1.14.6-reF1nd",
                    updater.asset_url("v1.14.6-reF1nd"), "d" * 64,
                )
            )
            self.assertEqual((package / "PKGBUILD").read_text(), before)


if __name__ == "__main__":
    unittest.main()
