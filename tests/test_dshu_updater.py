#!/usr/bin/env python3
"""Regression tests for the DSHU release updater (scripts/update-dshu.py)."""
from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("update_dshu", ROOT / "scripts/update-dshu.py")
assert SPEC and SPEC.loader
updater = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(updater)

SHA_NEW = "158a70cc8117655be387b50a68681fb8682b474f4e55cdbfceebf11db3939cfc"
SHA_OLD = "88c6f907f9cd2d604906652650c5fbcb3128081036cc24bb8ed194c758f0d19c"


def release(tag, *, digest=SHA_NEW, state="uploaded", draft=False, with_x64=True):
    version = tag[1:]
    assets = []
    if with_x64:
        assets.append({
            "name": updater.ASSET_NAME.format(version=version),
            "state": state,
            "digest": f"sha256:{digest}",
        })
    assets.append({"name": updater.ASSET_NAME.format(version=version).replace("x64", "arm64"), "state": state})
    return {"tag_name": tag, "draft": draft, "assets": assets}


class VersionTests(unittest.TestCase):
    def test_dotted_digits_are_parsed(self):
        self.assertEqual(updater.version_tuple("2026.12.31.0"), (2026, 12, 31, 0))

    def test_ordering_is_numeric_not_lexical(self):
        self.assertLess(updater.compare_versions("2026.9.1.0", "2026.10.1.0"), 0)
        self.assertLess(updater.compare_versions("2026.12.31.0", "2026.12.31.1"), 0)
        self.assertEqual(updater.compare_versions("2026.12.31.0", "2026.12.31.0"), 0)

    def test_other_shapes_are_rejected(self):
        for value in ("", "2026", "2026.12.31.0-rc1", "v2026.12.31.0-beta", "2026.12.31.0a"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                updater.version_tuple(value)


class FindReleaseTests(unittest.TestCase):
    def test_picks_first_release_with_x64_asset(self):
        releases = [release("v2027.1.1.0", with_x64=False), release("v2026.12.31.0")]
        self.assertEqual(updater.find_release(releases), ("2026.12.31.0", SHA_NEW))

    def test_skips_drafts_and_unknown_tags(self):
        releases = [release("v2027.1.0.0", draft=True), {"tag_name": "nightly", "assets": []}, release("v2026.12.31.0")]
        self.assertEqual(updater.find_release(releases)[0], "2026.12.31.0")

    def test_missing_digest_is_an_error(self):
        r = release("v2026.12.31.0")
        del r["assets"][0]["digest"]
        with self.assertRaisesRegex(ValueError, "digest"):
            updater.find_release([r])

    def test_no_packagable_release_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "no release"):
            updater.find_release([release("v2027.1.0.0", with_x64=False)])


class UpdateFilesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        pkgdir = self.root / "packages" / updater.PKGNAME
        pkgdir.mkdir(parents=True)
        (pkgdir / "PKGBUILD").write_text(
            'pkgver=2026.12.25.0\npkgrel=1\nsource=("x::https://example/DSHU-${pkgver}.deb")\n'
            f"sha256sums=('{SHA_OLD}')\n",
            encoding="utf-8",
        )
        (pkgdir / ".SRCINFO").write_text(
            "\tpkgver = 2026.12.25.0\n\tpkgrel = 1\n\tnoextract = old\n\tsource = old\n"
            f"\tsha256sums = {SHA_OLD}\n",
            encoding="utf-8",
        )

    def read(self):
        pkgdir = self.root / "packages" / updater.PKGNAME
        return (pkgdir / "PKGBUILD").read_text(), (pkgdir / ".SRCINFO").read_text()

    def test_newer_release_moves_every_pinned_field(self):
        self.assertTrue(updater.update_files(self.root, "2026.12.31.0", SHA_NEW))
        pkgbuild, srcinfo = self.read()
        self.assertIn("pkgver=2026.12.31.0\n", pkgbuild)
        self.assertIn(f"sha256sums=('{SHA_NEW}')", pkgbuild)
        self.assertIn("pkgver = 2026.12.31.0", srcinfo)
        self.assertIn("noextract = deepseek-harness-uncensored-bin-2026.12.31.0-x86_64.deb", srcinfo)
        self.assertIn("releases/download/v2026.12.31.0/DSHU-2026.12.31.0-linux-x64.deb", srcinfo)
        self.assertIn(f"sha256sums = {SHA_NEW}", srcinfo)

    def test_same_version_with_different_checksum_is_refused(self):
        with self.assertRaisesRegex(ValueError, "refusing"):
            updater.update_files(self.root, "2026.12.25.0", SHA_NEW)

    def test_older_release_does_not_move_the_pin(self):
        self.assertFalse(updater.update_files(self.root, "2026.11.1.0", SHA_NEW))
        self.assertIn("pkgver=2026.12.25.0", self.read()[0])

    def test_same_version_and_checksum_is_a_no_op(self):
        self.assertFalse(updater.update_files(self.root, "2026.12.25.0", SHA_OLD))


if __name__ == "__main__":
    unittest.main()

