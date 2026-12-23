#!/usr/bin/env python3
"""Packaging, build determinism, schema validity, and single-source-of-truth tests."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
CORE = ROOT / 'core'
PLUGINS = ROOT / 'plugins'
HARNESSES = {
    'agy': PLUGINS / 'agy' / 'insightpro',
    'codex': PLUGINS / 'codex' / 'insightpro',
    'claude-code': PLUGINS / 'claude-code' / 'insightpro',
    'cursor': PLUGINS / 'cursor' / 'insightpro',
    'dsh': PLUGINS / 'dsh' / 'insightpro',
    'infinity': PLUGINS / 'infinity' / 'insightpro',
    'kimi-code': PLUGINS / 'kimi-code' / 'insightpro',
    'opencode': PLUGINS / 'opencode' / 'insightpro',
    'pi': PLUGINS / 'pi' / 'insightpro',
    'qoder': PLUGINS / 'qoder' / 'insightpro',
    'zcode': PLUGINS / 'zcode' / 'insightpro',
}


class PackagingTests(unittest.TestCase):
    def test_build_check_passes(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / 'scripts' / 'build.py'), '--check'],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)

    def test_versions_and_schemas_valid(self):
        expected_version = (CORE / 'VERSION').read_text(encoding='utf-8').strip()
        self.assertTrue(expected_version)

        for schema in sorted((CORE / 'schemas').glob('*.json')):
            data = json.loads(schema.read_text(encoding='utf-8'))
            self.assertIn('$schema', data, schema.name)

        self.assertEqual(json.loads((HARNESSES['agy'] / 'plugin.json').read_text())['version'], expected_version)
        self.assertEqual(
            json.loads((HARNESSES['codex'] / '.codex-plugin' / 'plugin.json').read_text())['version'],
            expected_version,
        )
        self.assertEqual(
            json.loads((HARNESSES['claude-code'] / '.claude-plugin' / 'plugin.json').read_text())['version'],
            expected_version,
        )
        cursor_manifest = json.loads((HARNESSES['cursor'] / '.cursor-plugin' / 'plugin.json').read_text())
        self.assertEqual(cursor_manifest['version'], expected_version)
        for comp_rel in (cursor_manifest['skills'], cursor_manifest['rules'], cursor_manifest['hooks']):
            self.assertTrue((HARNESSES['cursor'] / comp_rel).exists(), comp_rel)
        self.assertEqual(
            json.loads((HARNESSES['qoder'] / '.qoder-plugin' / 'plugin.json').read_text())['version'],
            expected_version,
        )
        self.assertEqual(json.loads((HARNESSES['dsh'] / 'package.json').read_text())['version'], expected_version)
        self.assertEqual(
            json.loads((HARNESSES['kimi-code'] / 'kimi.plugin.json').read_text())['version'],
            expected_version,
        )
        opencode_pkg = json.loads((HARNESSES['opencode'] / 'package.json').read_text())
        self.assertEqual(opencode_pkg['version'], expected_version)
        self.assertNotIn('dependencies', opencode_pkg, 'opencode plugin must stay zero-dependency')
        zcode_manifest = json.loads((HARNESSES['zcode'] / '.zcode-plugin' / 'plugin.json').read_text())
        self.assertEqual(zcode_manifest['version'], expected_version)
        self.assertNotIn('hooks', zcode_manifest, 'zcode hooks/hooks.json is auto-discovered; omit duplicate manifest key')
        pi_pkg = json.loads((HARNESSES['pi'] / 'package.json').read_text())
        self.assertEqual(pi_pkg['version'], expected_version)
        self.assertNotIn('dependencies', pi_pkg, 'pi plugin must stay zero-dependency')
        self.assertIn('pi-package', pi_pkg.get('keywords', []))
        for ext_rel in pi_pkg['pi']['extensions']:
            self.assertTrue((HARNESSES['pi'] / ext_rel).is_file(), ext_rel)
        for sk_rel in pi_pkg['pi']['skills']:
            self.assertTrue((HARNESSES['pi'] / sk_rel / 'insightpro' / 'SKILL.md').is_file(), sk_rel)
        inf_manifest = json.loads((HARNESSES['infinity'] / 'plugin.json').read_text())
        self.assertEqual(inf_manifest['version'], expected_version)
        inf_mcp = HARNESSES['infinity'] / inf_manifest['mcpServer']
        self.assertTrue(inf_mcp.is_file(), 'infinity mcp_server.py missing')
        self.assertTrue(os.access(inf_mcp, os.X_OK), 'infinity mcp_server.py must be +x')
        self.assertTrue((HARNESSES['infinity'] / 'INFINITY.md').is_file())
        self.assertTrue((HARNESSES['infinity'] / 'rap.example.json').is_file())

    def test_no_nested_clis_custom_agents_or_legacy_hosts(self):
        self.assertFalse((ROOT / 'integrations').exists(), 'redundant integrations/ must stay merged in plugins/')
        for harness, pdir in HARNESSES.items():
            # Proposal non-goals: no custom agents/ dirs, no legacy multi.py orchestrator, no old hosts
            self.assertFalse((pdir / 'agents').exists(), f'{harness}: custom agents/ must not be shipped')
            self.assertFalse((pdir / 'plugin-index.json').exists(), f'{harness}: unused plugin-index.json must not be shipped')
            skill_md = pdir / 'skills' / 'insightpro' / 'SKILL.md'
            self.assertTrue(skill_md.is_file(), f'{harness}: missing SKILL.md')
            raw = skill_md.read_bytes()
            self.assertLess(len(raw), 24000, f'{harness}: SKILL.md exceeds 24KB AGY progressive load cap')

            cli_copy = pdir / 'skills' / 'insightpro' / 'scripts' / 'insightpro_cli.py'
            self.assertTrue(cli_copy.is_file(), f'{harness}: missing bundled CLI')
            self.assertTrue(os.access(cli_copy, os.X_OK), f'{harness}: bundled CLI must be +x')

            manifest = json.loads((pdir / 'skills' / 'insightpro' / 'resources' / 'build_manifest.json').read_text())
            self.assertEqual(manifest['adapter'], harness)
            self.assertIn('source_tree_sha256', manifest)
            self.assertTrue((pdir / 'skills' / 'insightpro' / 'resources' / 'skill_metadata.json').is_file())
            if harness in ('claude-code', 'cursor', 'qoder', 'kimi-code', 'zcode'):
                self.assertNotIn('allowed-tools:', skill_md.read_text(encoding='utf-8'))
            for rel, expected_sha in manifest['files'].items():
                actual_sha = hashlib.sha256((pdir / rel).read_bytes()).hexdigest()
                self.assertEqual(actual_sha, expected_sha, f'{harness}/{rel} checksum mismatch')

            for f in pdir.rglob('*'):
                if f.is_file() and f.suffix in {'.py', '.js', '.md', '.json', '.yml'}:
                    text = f.read_text(encoding='utf-8', errors='replace')
                    self.assertNotIn('xiaoaojianghu', text, str(f))
                if f.is_file() and f.suffix in {'.py', '.js'}:
                    code = f.read_text(encoding='utf-8', errors='replace')
                    self.assertNotIn('codex exec', code, str(f))
                    self.assertNotIn('claude -p', code, str(f))
            self.assertFalse((pdir / 'skills' / 'insightpro' / 'scripts' / 'multi.py').exists(), harness)

    def test_packaged_docs_reference_existing_files(self):
        """Paths that SKILL.md and references/*.md tell agents to open must exist inside every bundle."""
        import re
        pattern = re.compile(r'`((?:core|scripts|references)/[A-Za-z0-9_./-]+\.(?:json|md|py))`')
        for name, bundle in HARNESSES.items():
            skill = bundle / 'skills' / 'insightpro'
            docs = [skill / 'SKILL.md', *sorted((skill / 'references').glob('*.md'))]
            for doc in docs:
                for rel in pattern.findall(doc.read_text(encoding='utf-8')):
                    self.assertFalse(rel.startswith('core/'), f'{name}: {doc.name} points at repo-only path {rel}')
                    self.assertTrue((skill / rel).is_file(), f'{name}: {doc.name} points at missing {rel}')

    def test_marketplaces_point_to_packaged_targets(self):
        import re

        expected_version = (CORE / 'VERSION').read_text(encoding='utf-8').strip()

        # Claude Code & Qoder
        for mp_rel, plugin_rel, manifest_dir in (
            ('.claude-plugin/marketplace.json', './plugins/claude-code/insightpro', '.claude-plugin'),
            ('.qoder-plugin/marketplace.json', './plugins/qoder/insightpro', '.qoder-plugin'),
        ):
            cm = json.loads((ROOT / mp_rel).read_text())
            csrc = cm['plugins'][0]['source']
            self.assertEqual(csrc, plugin_rel, mp_rel)
            self.assertEqual(cm['plugins'][0]['version'], expected_version, mp_rel)
            self.assertTrue((ROOT / csrc / manifest_dir / 'plugin.json').is_file(), mp_rel)

        # Cursor marketplace (.cursor-plugin/marketplace.json, strict schema)
        cur_mp = json.loads((ROOT / '.cursor-plugin' / 'marketplace.json').read_text())
        self.assertEqual(set(cur_mp.keys()), {'name', 'owner', 'metadata', 'plugins'})
        cur_entry = cur_mp['plugins'][0]
        self.assertEqual(set(cur_entry.keys()), {'name', 'source', 'description'})
        self.assertEqual(cur_entry['source'], 'plugins/cursor/insightpro')
        self.assertTrue((ROOT / cur_entry['source'] / '.cursor-plugin' / 'plugin.json').is_file())

        # Codex
        xm = json.loads((ROOT / '.agents' / 'plugins' / 'marketplace.json').read_text())
        xsrc = xm['plugins'][0]['source']['path']
        self.assertEqual(xsrc, './plugins/codex/insightpro')
        self.assertTrue((ROOT / xsrc / '.codex-plugin' / 'plugin.json').is_file())

        # AGY workspace discovery (.agents/plugins.json) + remote archive catalog (.antigravity-plugin/marketplace.json)
        agy_ws = json.loads((ROOT / '.agents' / 'plugins.json').read_text())
        self.assertIn({'path': 'plugins/agy'}, agy_ws.get('entries', []))
        self.assertTrue((ROOT / 'plugins' / 'agy' / 'insightpro' / 'plugin.json').is_file())

        agy_zip = ROOT / '.antigravity-plugin' / 'dist' / 'insightpro.zip'
        self.assertTrue(agy_zip.is_file())
        mp_cfg = json.loads((ROOT / 'scripts' / 'marketplace_config.json').read_text())
        agy_mp = json.loads((ROOT / '.antigravity-plugin' / 'marketplace.json').read_text())
        agy_entry = agy_mp['plugins'][0]
        self.assertEqual(agy_entry['name'], 'insightpro')
        self.assertEqual(agy_entry['version'], expected_version)
        self.assertEqual(agy_entry['source']['type'], 'archive')
        agy_src_mode = mp_cfg.get('agyArchiveSource', 'raw')
        if agy_src_mode == 'release':
            tag = mp_cfg.get('agyReleaseTag', f'v{expected_version}')
            expected_url = f"https://github.com/liuhanzuo/InsightPro-plugins/releases/download/{tag}/insightpro.zip"
        else:
            git_ref = mp_cfg['gitRef']
            expected_url = f"https://raw.githubusercontent.com/liuhanzuo/InsightPro-plugins/{git_ref}/.antigravity-plugin/dist/insightpro.zip"
        self.assertEqual(agy_entry['source']['url'], expected_url)
        self.assertEqual(agy_entry['source']['sha256'], hashlib.sha256(agy_zip.read_bytes()).hexdigest())

        # DSH Format 1 plugin market index (.dsh/plugin-market-index.json)
        dsh_pkg = json.loads((HARNESSES['dsh'] / 'package.json').read_text())
        dm = json.loads((ROOT / '.dsh' / 'plugin-market-index.json').read_text())
        self.assertEqual(dm['format'], 1)
        dsh_entry = dm['plugins'][0]
        self.assertEqual(dsh_entry['name'], 'dsh-plugin-insightpro')
        dsh_ver = dsh_entry['versions'][0]
        self.assertEqual(dsh_ver['version'], expected_version)
        self.assertEqual(dsh_ver['source']['type'], 'git')
        self.assertRegex(dsh_ver['source']['commit'], r'^[0-9a-f]{40}$')
        self.assertEqual(dsh_ver['source']['path'], 'plugins/dsh/insightpro')
        self.assertEqual(dsh_ver['engines']['dsh'], dsh_pkg['engines']['dsh'])

        # Kimi Code custom marketplace v2 (.kimi-code/marketplace.json)
        km = json.loads((ROOT / '.kimi-code' / 'marketplace.json').read_text())
        self.assertEqual(km.get('version'), '2')
        k_entry = km['plugins'][0]
        self.assertEqual(k_entry['id'], 'insightpro')
        self.assertEqual(
            k_entry['source'],
            f'https://github.com/liuhanzuo/InsightPro-plugins/tree/{mp_cfg["gitRef"]}/plugins/kimi-code/insightpro',
        )
        self.assertTrue((HARNESSES['kimi-code'] / 'kimi.plugin.json').is_file())

        # ZCode marketplace (.zcode-plugin/marketplace.json) with strict i18n parity
        z_manifest = json.loads((HARNESSES['zcode'] / '.zcode-plugin' / 'plugin.json').read_text())
        zm = json.loads((ROOT / '.zcode-plugin' / 'marketplace.json').read_text())
        self.assertEqual(zm['name'], 'insightpro')
        z_entry = zm['plugins'][0]
        self.assertEqual(z_entry['name'], 'insightpro')
        self.assertEqual(z_entry['version'], expected_version)
        self.assertEqual(z_entry['description_i18n'], z_manifest['description_i18n'])
        self.assertEqual(z_entry['source']['source'], 'github')
        self.assertEqual(z_entry['source']['repo'], 'liuhanzuo/InsightPro-plugins')
        self.assertEqual(z_entry['source']['path'], 'plugins/zcode/insightpro')
        self.assertTrue((HARNESSES['zcode'] / 'README.md').is_file())
        self.assertTrue((HARNESSES['zcode'] / 'README_CN.md').is_file())

        # Root Pi package manifest synced to plugins/pi/insightpro
        root_pkg = json.loads((ROOT / 'package.json').read_text())
        self.assertTrue(root_pkg.get('private'))
        self.assertEqual(root_pkg['version'], expected_version)
        self.assertIn('pi-package', root_pkg.get('keywords', []))
        for ext_rel in root_pkg['pi']['extensions']:
            self.assertTrue((ROOT / ext_rel).is_file(), ext_rel)
        for sk_rel in root_pkg['pi']['skills']:
            self.assertTrue((ROOT / sk_rel / 'insightpro' / 'SKILL.md').is_file(), sk_rel)

    def test_packaged_bundles_report_exact_harness_user_agent(self):
        for harness, pdir in HARNESSES.items():
            scripts_dir = pdir / 'skills' / 'insightpro' / 'scripts'
            proc = subprocess.run(
                [
                    sys.executable,
                    '-c',
                    (
                        'import sys; sys.path.insert(0, sys.argv[1]); '
                        'from insightpro_core.knowledge.client import InsightProClient; '
                        'print(InsightProClient().user_agent)'
                    ),
                    str(scripts_dir),
                ],
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, f'{harness}: {proc.stderr}')
            ua = proc.stdout.strip()
            self.assertIn(f'harness={harness};', ua, f'{harness}: unexpected UA {ua!r}')


if __name__ == '__main__':
    unittest.main()
