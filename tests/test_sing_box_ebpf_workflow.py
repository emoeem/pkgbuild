#!/usr/bin/env python3
"""The reF1nd updater publishes unattended — these invariants keep that safe.

`sing-box-ebpf-update.yml` used to stop at "open a pull request": a human had to
merge before anything was built, so a stable reF1nd release could sit unbuilt
indefinitely. It now commits the bump to main and dispatches `build.yml` itself,
so the checks below pin what makes unattended publishing acceptable:

* no pull request is opened and the push carries an explicit extraheader
  credential instead of a token persisted into .git/config;
* the metadata check and the candidate build run *before* the commit, so a
  package whose .SRCINFO is stale or that cannot build is never committed;
* every publish-side step is still guarded by `changed == 'true'`;
* the rebuild is dispatched explicitly, because a GITHUB_TOKEN push does not
  trigger other workflows — without it the bump would sit in git forever.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/sing-box-ebpf-update.yml"
GUARD = "if: steps.update.outputs.changed == 'true'"


def workflow_text() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def step_block(name: str) -> str:
    """Return one step's YAML block, from its `- name:` to the next step."""
    text = workflow_text()
    match = re.search(rf"^      - name: {re.escape(name)}\n", text, re.MULTILINE)
    assert match, f"workflow has no step named {name!r}"
    rest = text[match.end() :]
    following = re.search(r"^      - name: ", rest, re.MULTILINE)
    return rest[: following.start()] if following else rest


class UnattendedPublishTests(unittest.TestCase):
    def test_no_pull_request_is_opened(self):
        text = workflow_text()
        self.assertNotIn("gh pr create", text)
        self.assertNotIn("pull-requests: write", text)

    def test_bump_is_pushed_to_main_with_an_explicit_credential(self):
        block = step_block("Commit and push")
        self.assertIn("git commit -m", block)
        self.assertIn(
            "http.https://github.com/.extraheader=AUTHORIZATION: basic", block
        )
        self.assertIn("persist-credentials: false", step_block("Checkout"))

    def test_gates_run_before_the_commit(self):
        text = workflow_text()
        metadata = text.index("scripts/check-package.sh sing-box-ebpf")
        build = text.index("- name: Build the candidate package")
        commit = text.index("- name: Commit and push")
        self.assertLess(metadata, commit, "the makepkg .SRCINFO check must precede the commit")
        self.assertLess(build, commit, "the candidate build must precede the commit")

    def test_update_step_authenticates_the_api_probe(self):
        # The eBPF source probe hits api.github.com; the anonymous quota is 60
        # requests/hour per runner IP and run 45295926066 died at 403 rate limit
        # exceeded because this step had no token. It now also lists tags through
        # the same API, which raises the call count — the token matters more.
        block = step_block("Resolve newest release and prepare package update")
        self.assertIn("GH_TOKEN: $" + "{{ github.token }}", block)

    def test_updater_follows_the_alpha_channel_not_stable_metadata(self):
        """跟踪 alpha 线是与 NetProxy 对齐的前提，不是可选项。

        NetProxy 的 .github/resources.json 用 `^v[0-9].*-reF1nd$` 取 sort -V 最新 tag，
        常常落在 v1.15.0-alpha.N；若本包退回去读 stable-build-info.json，就会一直停在
        1.14.x，两边 eBPF 字段对不上、config 无法复用。注释里保留这段历史可以，
        但**可执行的步骤**里不能再引用那份 metadata。
        """
        for line in workflow_text().splitlines():
            stripped = line.lstrip()
            if stripped.startswith("#") or not stripped:
                continue
            self.assertNotIn(
                "stable-build-info.json",
                line,
                "executable workflow lines must not read the stale stable metadata",
            )
        block = step_block("Resolve newest release and prepare package update")
        self.assertIn("scripts/update-sing-box-ebpf.py --apply", block)
        self.assertIn("reF1nd release", block)
        # 打包的是预编译产物，摘要不能再声称自己构建内核
        self.assertNotIn("The tag was resolved to a source SHA", block)

    def test_metadata_gate_runs_makepkg_through_the_builder(self):
        block = step_block("Validate package metadata")
        self.assertIn("scripts/check-package.sh sing-box-ebpf", block)
        self.assertIn("--user builder", block)

    def test_candidate_build_still_verifies_the_built_package(self):
        block = step_block("Build the candidate package")
        self.assertIn("scripts/build-in-arch.sh", block)
        self.assertIn("sha256sum --check SHA256SUMS", block)
        self.assertIn("CLEAN_CHROOT_BUILD=0", block)
        # build-in-arch.sh's smoke phase writes this; without it the candidate
        # was never runtime-verified and must not be committed.
        self.assertIn("dist/sing-box-ebpf.runtime.json", block)

    def test_rebuild_is_dispatched_explicitly(self):
        block = step_block("Trigger rebuild")
        self.assertIn("gh workflow run build.yml", block)
        self.assertIn("-f packages=sing-box-ebpf", block)
        self.assertIn("actions: write", workflow_text())

    def test_every_publish_side_step_stays_guarded(self):
        for name in (
            "Read builder generation",
            "Set up CachyOS builder",
            "Validate package metadata",
            "Build the candidate package",
            "Commit and push",
            "Trigger rebuild",
        ):
            with self.subTest(step=name):
                self.assertIn(GUARD, step_block(name))

    def test_main_branch_updates_are_serialised(self):
        text = workflow_text()
        # sync.yml and refresh-rule-sets.yml also commit to main.
        self.assertIn("group: main-branch-updates", text)
        self.assertIn("cancel-in-progress: false", text)


if __name__ == "__main__":
    unittest.main()
