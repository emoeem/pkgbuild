#!/usr/bin/env python3
"""The sing-box-ebpf build mode is decided: compile from the pinned source.

On 2026-10-12 the choice between (A) building this package from the reF1nd source
tag and (B) wrapping reF1nd's prebuilt static binary was settled as A, and the
rationale is written into the PKGBUILD header. These checks pin the mechanics
that option A is kept *for*, so moving to the prebuilt upstream binary has to be
a deliberate rewrite of `source=`/`prepare()`/`build()` instead of a quiet edit:

* the source is the git tag URL, so a checked-out tree exists for prepare();
* `_commit` is a full 40-hex pin and prepare() refuses a tag that moved off it;
* `sha256sums=('SKIP')` matches a git source (a real checksum would mean an
  archive, i.e. option B);
* the build is `CGO_ENABLED=0` with an explicit `with_ebpf` tag, and the binary
  is checked to really carry that tag;
* `.SRCINFO` carries the same pinned source line, so the metadata cannot drift.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKGBUILD = ROOT / "packages/sing-box-ebpf/PKGBUILD"
SRCINFO = ROOT / "packages/sing-box-ebpf/.SRCINFO"

SOURCE_RE = re.compile(
    r'^source=\("git\+https://github\.com/reF1nd/sing-box\.git#tag=\$\{_tag\}"\)$',
    re.MULTILINE,
)
COMMIT_RE = re.compile(r"^_commit=([0-9a-f]{40})\b", re.MULTILINE)
TAG_RE = re.compile(r"^_tag=(\S+)", re.MULTILINE)


def pkgbuild() -> str:
    return PKGBUILD.read_text(encoding="utf-8")


def function_body(name: str) -> str:
    """Return the text of one PKGBUILD shell function."""
    match = re.search(
        rf"^{name}\(\) \{{\n(.*?)^\}}$", pkgbuild(), re.MULTILINE | re.DOTALL
    )
    assert match, f"PKGBUILD has no {name}() function"
    return match.group(1)


def executable_lines(body: str) -> list[str]:
    """Drop blank lines and shell comments.

    Only for assertions about what the code *does*. A first version of the
    release/LDFLAGS check below matched the explanatory comment and stayed green
    while the actual read was replaced with an empty string — so assertions about
    behaviour have to look at executable lines.
    """
    return [
        line for line in body.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


class BuildModeTests(unittest.TestCase):
    def test_source_is_the_pinned_git_tag(self):
        self.assertRegex(pkgbuild(), SOURCE_RE)
        # A git source carries no checksum; a real digest would mean an archive.
        self.assertIn("sha256sums=('SKIP')", pkgbuild())

    def test_commit_pin_is_enforced_before_building(self):
        match = COMMIT_RE.search(pkgbuild())
        self.assertIsNotNone(match, "PKGBUILD must pin _commit to a full 40-hex sha")
        prepare = function_body("prepare")
        self.assertIn("git rev-parse HEAD", prepare)
        self.assertIn('"$actual_commit" != "$_commit"', prepare)
        self.assertIn("return 1", prepare)

    def test_build_is_static_go_carrying_with_ebpf(self):
        build = function_body("build")
        self.assertIn("CGO_ENABLED=0", build)
        self.assertRegex(pkgbuild(), re.compile(r"^    with_ebpf$", re.MULTILINE))
        # The tag list is this package's own, not upstream's build.yml.
        self.assertIn("go version -m sing-box | grep -q 'with_ebpf'", build)

    def test_badlinkname_is_kept_and_the_linker_allowance_comes_from_upstream(self):
        """badlinkname 必须留在标签里，Go 1.27 的链接期问题靠 -checklinkname=0 解决。

        2026-12-03 定位：Go 1.27 起 service/oomkiller 的两份 //go:linkname 变体都会
        命中 std 内部符号（encoding/json.encoderCache 与
        encoding/json/v2.lookupArshalerCache），报 "invalid reference to ..."。
        以前的修法是删掉 badlinkname 走 badcleanup_stub.go —— 那等于丢掉 OOM 兜底，
        且与 NetProxy 的 buildTags（含 badlinkname）不一致，配置无法复用。
        正确修法是补上上游 release/LDFLAGS 里的 -checklinkname=0。
        """
        text = pkgbuild()
        self.assertRegex(text, re.compile(r"^    badlinkname$", re.MULTILINE))
        build = function_body("build")
        # 从上游 LDFLAGS 取，而不是手抄一行 -checklinkname=0。
        # 必须查可执行行：注释里也写着 release/LDFLAGS，只 assertIn 会假绿。
        code = "\n".join(executable_lines(build))
        self.assertIn("$(cat release/LDFLAGS)", code)
        self.assertIn("buildvcs=false", build)
        # 产物必须真的带 badlinkname，否则标签被静默降级
        self.assertIn("go version -m sing-box | grep -q 'badlinkname'", build)

    def test_prepare_refuses_a_tree_without_the_linker_allowance(self):
        """上游若改了 LDFLAGS 却没修 linkname 写法，要在 prepare 就失败。"""
        prepare = function_body("prepare")
        code = "\n".join(executable_lines(prepare))
        self.assertIn("{ printf 'sing-box-ebpf: %s 缺少 release/LDFLAGS\\n'", code)
        self.assertIn("-checklinkname=0", code)
        self.assertIn("return 1", code)

    def test_tags_match_netproxys_build_tags(self):
        """与 NetProxy `.github/resources.json` 的 buildTags 对齐才有复用配置的意义。"""
        for tag in (
            "with_quic",
            "with_utls",
            "with_clash_api",
            "with_tailscale",
            "badlinkname",
            "tfogo_checklinkname0",
            "with_ebpf",
        ):
            with self.subTest(tag=tag):
                self.assertRegex(pkgbuild(), re.compile(rf"^    {tag}$", re.MULTILINE))

    def test_naive_outbound_stays_out(self):
        """with_naive_outbound 在 CGO_ENABLED=0 下编不过（cronet-go 无 linux 静态文件）。"""
        self.assertNotRegex(pkgbuild(), re.compile(r"^    with_naive_outbound$", re.MULTILINE))

    def test_srcinfo_source_matches_the_pinned_tag(self):
        tag = TAG_RE.search(pkgbuild())
        self.assertIsNotNone(tag)
        self.assertIn(
            f"\tsource = git+https://github.com/reF1nd/sing-box.git#tag={tag.group(1)}",
            SRCINFO.read_text(encoding="utf-8"),
        )


if __name__ == "__main__":
    unittest.main()
