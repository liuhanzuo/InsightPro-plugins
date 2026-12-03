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
    'dsh': PLUGINS / 'dsh' / 'dsh-plugin-insightpro',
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
        self.assertEqual(json.loads((HARNESSES['dsh'] / 'package.json').read_text())['version'], expected_version)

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
            if harness == 'claude-code':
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
        cm = json.loads((ROOT / '.claude-plugin' / 'marketplace.json').read_text())
        xm = json.loads((ROOT / '.agents' / 'plugins' / 'marketplace.json').read_text())
        csrc = cm['plugins'][0]['source']
        xsrc = xm['plugins'][0]['source']['path']
        self.assertEqual(csrc, './plugins/claude-code/insightpro')
        self.assertEqual(xsrc, './plugins/codex/insightpro')
        self.assertTrue((ROOT / csrc / '.claude-plugin' / 'plugin.json').is_file())
        self.assertTrue((ROOT / xsrc / '.codex-plugin' / 'plugin.json').is_file())


if __name__ == '__main__':
    unittest.main()
