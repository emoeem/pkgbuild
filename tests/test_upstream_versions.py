#!/usr/bin/env python3
import importlib.util
import json
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location('check_upstream_versions', ROOT / 'scripts/check-upstream-versions.py')
assert _SPEC is not None and _SPEC.loader is not None
_MODULE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)
load_definitions = _MODULE.load_definitions
pkgver_from_pkgbuild = _MODULE.pkgver_from_pkgbuild
validate_new_versions = _MODULE.validate_new_versions

class UpstreamVersionTests(unittest.TestCase):
    def test_all_requested_packages_have_sources(self):
        definitions, baselines = load_definitions(ROOT)
        expected = {'quirc', 'mpeghdec', 'ffmpeg-full', 'svt-av2', 'svt-jpeg-xs-git', 'vapoursynth-plugin-mlrt-ncnn-runtime',
                    'lensfun-master', 'whisper-cpp'}
        self.assertEqual(expected, set(definitions))
        self.assertEqual(expected, set(baselines))

    def test_git_pkgver_baseline_uses_short_commit_suffix(self):
        definitions, baselines = load_definitions(ROOT)
        # 与 packages/svt-jpeg-xs-git/PKGBUILD 的 pkgver 后缀同 commit 更新
        # （2026-11-05：上游 01bc7cc，前值 e0940ac 已漂移）。
        self.assertEqual('01bc7cc', baselines['svt-jpeg-xs-git'])
        self.assertEqual('git', definitions['svt-jpeg-xs-git']['source'])
        self.assertTrue(definitions['svt-jpeg-xs-git']['use_commit'])

    def test_explicit_baselines_cover_vendored_dependencies(self):
        definitions, baselines = load_definitions(ROOT)
        # Phase 4：lensfun/whisper.cpp 是 vendored 依赖，基线不来自 pkgver。
        # 与 packages/ffmpeg-full/.lensfun-pin 同 commit 更新
        # （76a0847：上游 37238fc，前值 52cf1a7 已随 pin 前进）。
        # whisper-cpp 的基线是 pkgvar:_whispercpp_ver，所以 AUR 同步把
        # _whispercpp_ver 抬版本时这两处字面量必须同步（50224ec: 1.9.5 -> 1.9.6）。
        self.assertEqual('37238fc', baselines['lensfun-master'])
        self.assertEqual('1.9.6', baselines['whisper-cpp'])
        self.assertEqual('git', definitions['lensfun-master']['source'])
        self.assertTrue(definitions['lensfun-master']['use_commit'])

    def test_release_sources_are_not_aur_sources(self):
        definitions, _ = load_definitions(ROOT)
        self.assertEqual('github', definitions['ffmpeg-full']['source'])
        self.assertEqual('github', definitions['quirc']['source'])
        self.assertEqual('github', definitions['mpeghdec']['source'])

    def test_combined_config_writer_produces_valid_toml_and_baselines(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            report = tmp / 'report.json'
            env = {k: v for k, v in __import__('os').environ.items() if k != 'GITHUB_TOKEN'}
            subprocess.run([
                sys.executable, str(ROOT / 'scripts/check-upstream-versions.py'),
                '--root', str(ROOT), '--config', str(tmp / 'sources.toml'),
                '--oldver', str(tmp / 'oldver.json'), '--newver', str(tmp / 'newver.json'),
                '--report', str(report),
            ], check=True, capture_output=True, text=True, env=env)
            config = tomllib.loads((tmp / 'sources.toml').read_text(encoding='utf-8'))
            oldver = json.loads((tmp / 'oldver.json').read_text(encoding='utf-8'))
            expected = {'quirc', 'mpeghdec', 'ffmpeg-full', 'svt-av2', 'svt-jpeg-xs-git', 'vapoursynth-plugin-mlrt-ncnn-runtime',
                        'lensfun-master', 'whisper-cpp'}
            self.assertIn('__config__', config)
            self.assertNotIn('keyfile', config['__config__'])
            self.assertEqual(expected, set(oldver))
            self.assertEqual('01bc7cc', oldver['svt-jpeg-xs-git'])
            self.assertEqual('37238fc', oldver['lensfun-master'])
            self.assertEqual('1.9.6', oldver['whisper-cpp'])

    def test_github_token_env_injects_keyfile_for_nvchecker(self):
        # runner IP 池打满匿名 60 req/h 配额导致 github source 403;有
        # GITHUB_TOKEN 时必须落 keyfile(__config__ 不透传 token)。
        import os
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            report = tmp / 'report.json'
            env = dict(os.environ, GITHUB_TOKEN='ghs_test_token')
            subprocess.run([
                sys.executable, str(ROOT / 'scripts/check-upstream-versions.py'),
                '--root', str(ROOT), '--config', str(tmp / 'sources.toml'),
                '--oldver', str(tmp / 'oldver.json'), '--newver', str(tmp / 'newver.json'),
                '--report', str(report),
            ], check=True, capture_output=True, text=True, env=env)
            config = tomllib.loads((tmp / 'sources.toml').read_text(encoding='utf-8'))
            self.assertEqual('keys.toml', config['__config__']['keyfile'])
            keys = tomllib.loads((tmp / 'keys.toml').read_text(encoding='utf-8'))
            self.assertEqual('ghs_test_token', keys['keys']['github'])

    def test_missing_upstream_results_fail_instead_of_looking_clean(self):
        with self.assertRaisesRegex(ValueError, 'refusing to report a clean scan'):
            validate_new_versions({'quirc', 'mpeghdec'}, {'quirc': '1.2.3'})

    def test_missing_upstream_results_are_not_treated_as_clean(self):
        with self.assertRaisesRegex(ValueError, 'no version for: quirc'):
            _MODULE.validate_new_versions({'quirc', 'mpeghdec'}, {'mpeghdec': '4.0.1'})

    def test_newver_schema_v2_envelope_is_unwrapped(self):
        # nvchecker ≥2.x 的带版本外壳:{"version": 2, "data": {name: {"version": ...}}}
        data = {'version': 2, 'data': {'quirc': {'version': '1.2'}, 'mpeghdec': {'version': '4.0.1', 'url': 'x'}}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'newver.json'
            path.write_text(json.dumps(data), encoding='utf-8')
            self.assertEqual({'quirc': '1.2', 'mpeghdec': '4.0.1'}, _MODULE.load_new_versions(path))

    def test_newver_flat_schema_still_loads(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'newver.json'
            path.write_text(json.dumps({'quirc': '1.2'}), encoding='utf-8')
            self.assertEqual({'quirc': '1.2'}, _MODULE.load_new_versions(path))

    def test_nvcmp_line_parses_both_arrow_directions(self):
        # nvcmp 对 commit 源的箭头方向由 hex sha 的数字段决定,是任意的;
        # 两种箭头都必须进报告,否则 git 包的上游更新会被静默丢弃。
        forward = _MODULE.parse_nvcmp_line('demo v1.0 -> v1.1')
        self.assertEqual({'package': 'demo', 'current': 'v1.0', 'upstream': 'v1.1'}, forward)
        backward = _MODULE.parse_nvcmp_line('svt-jpeg-xs-git e0940ac <- e5a61be')
        self.assertEqual({'package': 'svt-jpeg-xs-git', 'current': 'e0940ac', 'upstream': 'e5a61be'}, backward)
        self.assertIsNone(_MODULE.parse_nvcmp_line('nothing to compare here'))

    def test_published_baseline_normalization(self):
        # 发布版本 -> 可比基线:剥 epoch/pkgrel,git 提交源取 .g<sha> 短哈希
        git_def = {'source': 'git', 'use_commit': True}
        release_def = {'source': 'github'}
        self.assertEqual('e5a61be', _MODULE.published_baseline('0.9.0.r123.ge5a61be-1', git_def))
        self.assertEqual('v15.14', _MODULE.published_baseline('v15.14-2', release_def))
        self.assertEqual('9.0.2', _MODULE.published_baseline('1:9.0.2-2.6', release_def))
        self.assertEqual('1.2', _MODULE.published_baseline('1.2', release_def))

    def test_resolve_baselines_prefers_published_and_falls_back(self):
        definitions = {'a': {'source': 'github'}, 'b': {'source': 'git', 'use_commit': True}}
        # PKGBUILD 侧基线由 load_definitions 归一过(use_commit 已取短哈希)
        pkgbuild = {'a': 'old', 'b': 'deadbee'}
        baselines, origin = _MODULE.resolve_baselines(definitions, pkgbuild, {'a': 'new-3'})
        self.assertEqual('new', baselines['a'])
        self.assertEqual('published', origin['a'])
        self.assertEqual('deadbee', baselines['b'])
        self.assertEqual('pkgbuild', origin['b'])
        # 仓库还没有发布时(首次运行),全部回退 PKGBUILD
        baselines, origin = _MODULE.resolve_baselines(definitions, pkgbuild, None)
        self.assertEqual('old', baselines['a'])
        self.assertEqual('pkgbuild', origin['a'])

    def test_parse_db_members_reads_repo_add_layout(self):
        import io
        import tarfile
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode='w:') as tar:
            for entry, name, version in (
                ('ffmpeg-full-9.0.2-2.6', 'ffmpeg-full', '9.0.2-2.6'),
                ('svt-jpeg-xs-git-0.9.0.r123.ge5a61be-1', 'svt-jpeg-xs-git', '0.9.0.r123.ge5a61be-1'),
            ):
                desc = f'%FILENAME%\n{entry}-x86_64.pkg.tar.zst\n%NAME%\n{name}\n%VERSION%\n{version}\n%BASE%\n{name}\n'
                info = tarfile.TarInfo(f'{entry}/desc')
                payload = desc.encode(encoding='utf-8')
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
        buffer.seek(0)
        self.assertEqual(
            {'ffmpeg-full': '9.0.2-2.6', 'svt-jpeg-xs-git': '0.9.0.r123.ge5a61be-1'},
            _MODULE.parse_db_members(buffer),
        )

    def test_literal_pkgver_parser(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'PKGBUILD'
            path.write_text("pkgname=x\npkgver='1.2.3'\n", encoding='utf-8')
            self.assertEqual('1.2.3', pkgver_from_pkgbuild(path))

if __name__ == '__main__': unittest.main()
