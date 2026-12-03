#!/usr/bin/env python3
"""Regression tests for the reF1nd stable-release updater."""
from __future__ import annotations

import importlib.util
import os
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
        # 同名 alpha 按数字递增：alpha.9 < alpha.15 < alpha.16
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
        # 大版本优先于小版本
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

    def test_newest_tag_picks_highest_alpha(self):
        tags = [
            "v1.14.4-reF1nd",
            "v1.14.6-reF1nd",
            "v1.15.0-alpha.9-reF1nd",
            "v1.15.0-alpha.15-reF1nd",
            "v1.15.0-alpha.16-reF1nd",
            "v1.15.0-alpha.2-reF1nd",
        ]
        self.assertEqual(updater.newest_tag(tags), "v1.15.0-alpha.16-reF1nd")

    def test_newest_tag_ignores_non_release_tags(self):
        # 不带 -reF1nd 的 tag 与随便的字符串都不是 reF1nd 的发布，不能参与比较；
        # 而 v2.0.0-rc1-reF1nd 一旦真出现，按版本号它本就该赢（与 NetProxy 的
        # `sort -V | tail -1` 同义），所以这里只用不合规的 tag 做噪声。
        tags = ["v1.14.6-reF1nd", "v1.15.0-alpha.16", "nightly", "release-v1.15"]
        self.assertEqual(updater.newest_tag(tags), "v1.14.6-reF1nd")

    def test_tag_to_pkgver_is_pacman_ordered(self):
        self.assertEqual(updater.tag_to_pkgver("v1.15.0-alpha.16-reF1nd"), "1.15.0.alpha.16.ref1nd")
        self.assertEqual(updater.tag_to_pkgver("v1.14.6-reF1nd"), "1.14.6.ref1nd")

    def test_checks_tag_sha_and_ebpf_capability(self):
        completed = type("Completed", (), {"stdout": "a" * 40 + "\trefs/tags/v1.14.3-reF1nd\n"})()
        with patch.object(updater.subprocess, "run", return_value=completed), \
             patch.object(updater, "fetch_text", side_effect=[
                 "//go:build with_ebpf && linux\nimport \"protocol/ebpf\"",
                 "type EBPFInboundOptions struct {}",
             ]), \
             patch.object(updater, "fetch_json", return_value=[{"name": "inbound.go"}]):
            self.assertEqual(updater.validate_release("1.14.3-reF1nd", "a" * 40), "v1.14.3-reF1nd")

    def test_rejects_tag_commit_mismatch(self):
        completed = type("Completed", (), {"stdout": "b" * 40 + "\trefs/tags/v1.14.3-reF1nd\n"})()
        with patch.object(updater.subprocess, "run", return_value=completed), self.assertRaises(ValueError):
            updater.validate_release("1.14.3-reF1nd", "a" * 40)

    def test_updates_pkgbuild_and_srcinfo_together_in_fixture(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            package = root / "packages/sing-box-ebpf"
            package.mkdir(parents=True)
            shutil.copy2(ROOT / "packages/sing-box-ebpf/PKGBUILD", package / "PKGBUILD")
            shutil.copy2(ROOT / "packages/sing-box-ebpf/.SRCINFO", package / ".SRCINFO")
            current_tag, current_sha, _, current_version = updater.current_values(
                (package / "PKGBUILD").read_text()
            )
            major, minor, patch = updater.version_tuple(current_version + "-reF1nd")
            next_version = f"{major}.{minor}.{patch + 1}-reF1nd"
            next_tag = "v" + next_version
            next_pkgver = next_version.removesuffix("-reF1nd") + ".ref1nd"
            changed = updater.update_files(root, next_tag, "a" * 40, next_version)
            self.assertTrue(changed)
            pkgbuild = (package / "PKGBUILD").read_text()
            srcinfo = (package / ".SRCINFO").read_text()
            self.assertIn("_tag=" + next_tag, pkgbuild)
            self.assertIn("_commit=" + "a" * 40, pkgbuild)
            self.assertIn("pkgver=" + next_pkgver, pkgbuild)
            self.assertIn("pkgrel=1", pkgbuild)
            self.assertIn("pkgver = " + next_pkgver, srcinfo)
            self.assertIn("pkgrel = 1", srcinfo)
            self.assertIn("#tag=" + next_tag, srcinfo)

    def test_same_version_with_different_sha_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            package = root / "packages/sing-box-ebpf"
            package.mkdir(parents=True)
            shutil.copy2(ROOT / "packages/sing-box-ebpf/PKGBUILD", package / "PKGBUILD")
            shutil.copy2(ROOT / "packages/sing-box-ebpf/.SRCINFO", package / ".SRCINFO")
            pkgbuild_text = (package / "PKGBUILD").read_text()
            current_tag, current_sha, _, current_version = updater.current_values(pkgbuild_text)
            with self.assertRaisesRegex(ValueError, "differs"):
                updater.update_files(
                    root, current_tag, "a" * 40, current_version + "-reF1nd"
                )


if __name__ == "__main__":
    unittest.main()
