#!/usr/bin/env python3
"""The sing-box-ebpf build mode is decided: repack reF1nd's prebuilt binary.

2026-10-12 选的是「方案 A：从 reF1nd 源码 tag 自己 go build」，2026-12-03 改为
「方案 B：重打包 reF1nd/sing-box-releases 的预编译产物」。理由写在 PKGBUILD 头部：
上游产物的标签集是完整集（含 with_dhcp/with_acme/with_ccm/with_ocm/
with_cloudflared/with_naive_outbound），与 Android 端 NetProxy 内核同源，而且
不用再自己维护 GOAMD64/标签集/-checklinkname=0 这一整套与上游同步的负担。

这些检查把方案 B 的机制钉住，让「改回源码构建」必须是一次刻意的重写，而不是
顺手一改就悄悄漂移：

* source= 指向 release asset 而不是 git tag，且 sha256sums 是真 digest
  （git 源码没有 digest，所以这条本身就排除了方案 A）；
* `.build-strategy` 必须声明 binary-repack，且 PKGBUILD 不能有 pkgver()
  （check-package-manifests.py 对这两者做交叉校验）；
* 产物是动态链接的 glibc 变体，depends 必须声明 glibc；
* check() 用上游二进制自己的 `version` 输出核对 _tag/_commit，并确认带 with_ebpf；
* .SRCINFO 的 source/sha256sums 与 PKGBUILD 逐字一致。
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "packages/sing-box-ebpf"
PKGBUILD = PACKAGE / "PKGBUILD"
SRCINFO = PACKAGE / ".SRCINFO"
STRATEGY = PACKAGE / ".build-strategy"

# 上游资产名里的版本号不带 tag 的前导 `v`：v1.15.0-alpha.16-reF1nd ->
# sing-box-1.15.0-alpha.16-reF1nd-linux-amd64v3-glibc.tar.gz
#
# 更新脚本（scripts/update-sing-box-ebpf.py）每次都把 `_tag` 的具体值写进
# source=，而不是保留 `${_tag}` 模板；因此这里不钉字面 tag，只要求 URL 里的
# tag 与 `_tag=` 相同、资产名里的版本号是去掉前导 v 的那个。
SOURCE_RE = re.compile(
    r'^source=\("https://github\.com/reF1nd/sing-box-releases/releases/download/'
    r'([^/"]+)/sing-box-([^/"]+)-linux-amd64v3-glibc\.tar\.gz"\)$',
    re.MULTILINE,
)
SHA256_RE = re.compile(r"^sha256sums=\('([0-9a-f]{64})'\)$", re.MULTILINE)
COMMIT_RE = re.compile(r"^_commit=([0-9a-f]{40})\b", re.MULTILINE)
TAG_RE = re.compile(r"^_tag=(\S+)", re.MULTILINE)
PKGVER_FUNCTION_RE = re.compile(r"^pkgver\(\)\s*\{", re.MULTILINE)


def pkgbuild() -> str:
    return PKGBUILD.read_text(encoding="utf-8")


def srcinfo() -> str:
    return SRCINFO.read_text(encoding="utf-8")


def function_body(name: str) -> str:
    """Return the text of one PKGBUILD shell function."""
    match = re.search(
        rf"^{name}\(\) \{{\n(.*?)^\}}$", pkgbuild(), re.MULTILINE | re.DOTALL
    )
    assert match, f"PKGBUILD has no {name}() function"
    return match.group(1)


def executable_lines(body: str) -> list[str]:
    """Drop blank lines and shell comments.

    Only for assertions about what the code *does*. An earlier version of the
    release/LDFLAGS check matched the explanatory comment and stayed green while
    the actual read was replaced with an empty string — so assertions about
    behaviour have to look at executable lines.
    """
    return [
        line for line in body.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


class BuildModeTests(unittest.TestCase):
    def test_source_is_the_published_release_asset(self):
        """方案 B：source 是预编译产物，不是 git tag。"""
        match = SOURCE_RE.search(pkgbuild())
        self.assertIsNotNone(match, "source= must point at the release asset")
        tag = TAG_RE.search(pkgbuild())
        self.assertIsNotNone(tag)
        self.assertEqual(match.group(1), tag.group(1), "source URL tag must match _tag")
        self.assertEqual(match.group(2), match.group(1).removeprefix("v"))
        # 方案 A 的指纹必须消失，否则说明只改了一半
        self.assertNotRegex(pkgbuild(), re.compile(r"git\+https://", re.MULTILINE))

    def test_checksum_is_a_real_digest(self):
        """git 源码只能是 SKIP；有真 digest 就等于声明了「打的是别人的字节」。"""
        self.assertNotIn("sha256sums=('SKIP')", pkgbuild())
        self.assertRegex(pkgbuild(), SHA256_RE)

    def test_strategy_is_binary_repack(self):
        """.build-strategy 与 pkgver() 的交叉校验（check-package-manifests.py）。"""
        value = [
            line for line in STRATEGY.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        self.assertEqual(value, ["binary-repack"])
        # binary-repack 一旦带 pkgver() 会被 manifest 政策直接判错
        self.assertNotRegex(pkgbuild(), PKGVER_FUNCTION_RE)

    def test_depends_on_glibc_because_the_asset_is_dynamic(self):
        """amd64v3-glibc 产物 NEEDED libc.so.6 等，必须声明 glibc 运行时依赖。"""
        self.assertRegex(pkgbuild(), re.compile(r"^depends=\('glibc'\)$", re.MULTILINE))
        self.assertIn("\tdepends = glibc", srcinfo())

    def test_check_verifies_the_upstream_build_identity(self):
        """预编译产物没有源码可验，只能核对上游自己写进二进制的版本信息。"""
        check = function_body("check")
        code = "\n".join(executable_lines(check))
        # 版本号：上游注入的 constant.Version 不带 v（tag 才带），少一个 ${_tag#v}
        # 就会让 check() 永远失败 —— 已用真实产物验证过这个坑。
        self.assertIn('grep -qx "sing-box version ${_tag#v}"', code)
        self.assertNotIn('grep -qx "sing-box version ${_tag}"', code)
        # vcs revision：锁死「这确实是这个 commit 的构建」
        self.assertIn('grep -qx "Revision: ${_commit}"', code)
        # 包名叫 ebpf 就必须真带 with_ebpf
        self.assertIn("grep -q 'with_ebpf'", code)
        self.assertIn("return 1", code)

    def test_commit_pin_is_a_full_sha(self):
        match = COMMIT_RE.search(pkgbuild())
        self.assertIsNotNone(match, "PKGBUILD must pin _commit to a full 40-hex sha")

    def test_no_go_build_remains(self):
        """方案 B 不编任何代码：build() 必须不存在，go/标签集必须清干净。"""
        self.assertNotRegex(pkgbuild(), re.compile(r"^build\(\)\s*\{", re.MULTILINE))
        text = "\n".join(executable_lines(pkgbuild()))
        for remnant in ("CGO_ENABLED", "go build", "makedepends=(", "_tags=("):
            with self.subTest(remnant=remnant):
                self.assertNotIn(remnant, text)

    def test_packages_the_binary_the_license_and_the_units(self):
        package = function_body("package")
        self.assertIn('install -Dm755 sing-box "$pkgdir/usr/bin/sing-box"', package)
        self.assertIn("LICENSE", package)
        self.assertIn("usr/lib/systemd/system/sing-box.service", package)
        self.assertIn("usr/lib/systemd/system/sing-box@.service", package)

    def test_srcinfo_matches_the_pinned_source_and_digest(self):
        tag = TAG_RE.search(pkgbuild())
        checksum = SHA256_RE.search(pkgbuild())
        self.assertIsNotNone(tag)
        self.assertIsNotNone(checksum)
        text = srcinfo()
        self.assertIn(
            "\tsource = https://github.com/reF1nd/sing-box-releases/releases/download/"
            f"{tag.group(1)}/sing-box-{tag.group(1).removeprefix('v')}"
            "-linux-amd64v3-glibc.tar.gz",
            text,
        )
        self.assertIn(f"\tsha256sums = {checksum.group(1)}", text)


if __name__ == "__main__":
    unittest.main()
