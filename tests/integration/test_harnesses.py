#!/usr/bin/env python3
"""Cross-harness manifest validation and isolated install checks."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
PLUGINS = ROOT / 'plugins'
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _resolve_qoder_cli():
    for name in ('qodercli', 'qoder'):
        found = shutil.which(name)
        if found:
            return found
    for candidate in (
        Path.home() / '.local' / 'bin' / 'qodercli',
        Path.home() / '.qoder' / 'bin' / 'qodercli',
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


AGY_BIN = shutil.which('agy')
CODEX_BIN = shutil.which('codex')
CLAUDE_BIN = shutil.which('claude')
DSH_BIN = shutil.which('dsh')
QODER_BIN = _resolve_qoder_cli()
NODE_BIN = shutil.which('node')


class HarnessIntegrationTests(unittest.TestCase):
    @unittest.skipUnless(AGY_BIN, 'agy CLI not installed')
    def test_agy_strict_plugin_validate(self):
        targets = (
            PLUGINS / 'agy' / 'insightpro',
            ROOT / '.antigravity-plugin' / 'dist' / 'insightpro.zip',
        )
        for target in targets:
            proc = subprocess.run(
                [AGY_BIN, 'plugin', 'validate', str(target), '--strict', '--json'],
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, f'{target}: {proc.stderr}\n{proc.stdout}')
            data = json.loads(proc.stdout)
            self.assertEqual(data['name'], 'insightpro')
            self.assertEqual(data['components']['skills'], 1)
            self.assertEqual(data['components']['hooks'], 1)
            self.assertEqual(data['components']['rules'], 1)
            errs = [f for f in data.get('findings', []) if f.get('severity') in ('error', 'warning')]
            self.assertEqual(errs, [], data)

    @unittest.skipUnless(
        AGY_BIN
        and os.environ.get('INSIGHTPRO_LIVE') == '1'
        and os.environ.get('INSIGHTPRO_VERIFY_REMOTE_MARKETPLACE') == '1',
        'set INSIGHTPRO_LIVE=1 and INSIGHTPRO_VERIFY_REMOTE_MARKETPLACE=1 after pushing archive to origin',
    )
    def test_agy_remote_marketplace_validate(self):
        proc = subprocess.run(
            [AGY_BIN, 'plugin', 'validate', str(ROOT / '.antigravity-plugin' / 'marketplace.json'), '--strict', '--json'],
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        data = json.loads(proc.stdout)
        self.assertEqual(data.get('findings', []), [], data)
        self.assertEqual(len(data.get('plugins', [])), 1, data)
        plug = data['plugins'][0]
        errs = [f for f in plug.get('findings', []) if f.get('severity') in ('error', 'warning')]
        self.assertEqual(errs, [], plug)
        self.assertEqual(plug['components']['skills'], 1)
        self.assertEqual(plug['components']['hooks'], 1)
        self.assertEqual(plug['components']['rules'], 1)

    @unittest.skipUnless(CODEX_BIN, 'codex CLI not installed')
    def test_codex_isolated_marketplace_and_plugin_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, CODEX_HOME=tmp)
            r_add_mp = subprocess.run(
                [CODEX_BIN, 'plugin', 'marketplace', 'add', str(ROOT)],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            self.assertEqual(r_add_mp.returncode, 0, r_add_mp.stderr + r_add_mp.stdout)

            r_add = subprocess.run(
                [CODEX_BIN, 'plugin', 'add', 'insightpro@insightpro'],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            self.assertEqual(r_add.returncode, 0, r_add.stderr + r_add.stdout)

            r_list = subprocess.run(
                [CODEX_BIN, 'plugin', 'list', '--json'],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            self.assertEqual(r_list.returncode, 0, r_list.stderr + r_list.stdout)
            self.assertIn('insightpro', r_list.stdout)

            r_rm = subprocess.run(
                [CODEX_BIN, 'plugin', 'remove', 'insightpro@insightpro'],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            self.assertEqual(r_rm.returncode, 0, r_rm.stderr + r_rm.stdout)

    @unittest.skipUnless(CLAUDE_BIN, 'claude CLI not installed')
    def test_claude_code_plugin_and_marketplace_validate(self):
        for target in (str(PLUGINS / 'claude-code' / 'insightpro'), str(ROOT)):
            proc = subprocess.run(
                [CLAUDE_BIN, 'plugin', 'validate', target],
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, f'{target}: {proc.stderr}\n{proc.stdout}')
            self.assertRegex(proc.stdout, r'(?i)validation\s*passed')

    @unittest.skipUnless(DSH_BIN, 'dsh CLI not installed')
    def test_dsh_isolated_plugin_add_and_dump_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, DSH_HOME=tmp, HOME=tmp)
            r_add = subprocess.run(
                [DSH_BIN, 'plugin', '--profile', 'test-insightpro', 'add', str(PLUGINS / 'dsh' / 'insightpro')],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            self.assertEqual(r_add.returncode, 0, r_add.stderr + r_add.stdout)

            r_dump = subprocess.run(
                [DSH_BIN, '--profile', 'test-insightpro', '--dump-config'],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            self.assertEqual(r_dump.returncode, 0, r_dump.stderr + r_dump.stdout)
            self.assertIn('name: dsh-plugin-insightpro', r_dump.stdout)

    @unittest.skipUnless(NODE_BIN, 'node not installed')
    def test_dsh_cordis_skill_provider_runtime_contract(self):
        bundle_js = (PLUGINS / 'dsh' / 'insightpro' / 'index.js').as_uri()
        script = f"""
import * as mod from {json.dumps(bundle_js)};
let registeredFactory = null;
const ctx = {{
  logger: {{ warn: (m) => console.error(m) }},
  skills: {{
    registerProvider(factory) {{
      registeredFactory = factory;
      return () => {{}};
    }}
  }}
}};
mod.apply(ctx, {{}});
const provider = registeredFactory({{ invalidate() {{}} }});
const listed = await provider.list({{}});
const got = await provider.get(listed.candidates[0], {{}});
console.log(JSON.stringify({{ listed, got }}));
"""
        proc = subprocess.run(
            [NODE_BIN, '--input-type=module', '-e', script],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        out = json.loads(proc.stdout)
        cand = out['listed']['candidates'][0]
        self.assertEqual(cand['name'], 'insightpro')
        self.assertEqual(cand['rank'], 600)
        self.assertTrue(Path(cand['resourceBase']['path']).is_dir())
        content = out['got']['content']
        self.assertIn('## Resolved DSH Runtime Paths', content)
        self.assertIn('insightpro_cli.py', content)
        self.assertIn('Direct Lookup', content)

    @unittest.skipUnless(NODE_BIN and DSH_BIN, 'node and dsh CLI required for DSH market index contract test')
    def test_dsh_market_index_validator_contract(self):
        dsh_dir = Path(DSH_BIN).resolve().parent
        market_rel = Path('node_modules') / '@deepseek-ai' / 'dsh-plugin-market-index' / 'lib' / 'index.js'
        market_mod = next((p / market_rel for p in (dsh_dir, *dsh_dir.parents) if (p / market_rel).is_file()), None)
        if market_mod is None:
            self.skipTest(f'@deepseek-ai/dsh-plugin-market-index not found from {dsh_dir}')
        mp_cfg = json.loads((ROOT / 'scripts' / 'marketplace_config.json').read_text(encoding='utf-8'))
        expected_version = (ROOT / 'core' / 'VERSION').read_text(encoding='utf-8').strip()
        index_url = (
            f'https://raw.githubusercontent.com/liuhanzuo/InsightPro-plugins/{mp_cfg["gitRef"]}/.dsh/plugin-market-index.json'
        )
        index_path = ROOT / '.dsh' / 'plugin-market-index.json'
        script = f"""
import fs from 'node:fs';
const mod = await import({json.dumps(market_mod.as_uri())});
const raw = JSON.parse(fs.readFileSync({json.dumps(str(index_path))}, 'utf8'));
const parsed = mod.parseMarketIndex(raw, {json.dumps(index_url)});
const plugin = parsed.plugins[0];
const target = mod.marketInstallTarget(plugin.name, plugin.versions[0]);
console.log(JSON.stringify({{ format: parsed.format, name: plugin.name, version: plugin.versions[0].version, target }}));
"""
        proc = subprocess.run(
            [NODE_BIN, '--input-type=module', '-e', script],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        out = json.loads(proc.stdout)
        self.assertEqual(out['format'], 1)
        self.assertEqual(out['name'], 'dsh-plugin-insightpro')
        self.assertEqual(out['version'], expected_version)
        self.assertEqual(
            out['target']['spec'],
            f'git+https://github.com/liuhanzuo/InsightPro-plugins.git#{mp_cfg["dshCommit"]}&path:/plugins/dsh/insightpro',
        )

    @unittest.skipUnless(QODER_BIN, 'qodercli not installed')
    def test_qoder_plugin_validate_and_isolated_marketplace_lifecycle(self):
        expected_version = (ROOT / 'core' / 'VERSION').read_text(encoding='utf-8').strip()
        qoder_plugin = PLUGINS / 'qoder' / 'insightpro'
        proc = subprocess.run(
            [QODER_BIN, 'plugins', 'validate', '--strict', '--json', str(qoder_plugin)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, f'{qoder_plugin}: {proc.stderr}\n{proc.stdout}')
        val = json.loads(proc.stdout)
        self.assertTrue(val.get('ok'), val)
        rep = val['report']
        self.assertTrue(rep.get('valid'), rep)
        self.assertEqual(rep['target']['manifestPath'], '.qoder-plugin/plugin.json')
        self.assertEqual(rep['plugin']['name'], 'insightpro')
        self.assertEqual(rep['plugin']['version'], expected_version)
        self.assertEqual(rep['summary']['errorCount'], 0, rep)
        self.assertEqual(rep['summary']['warningCount'], 0, rep)
        self.assertEqual([s['name'] for s in rep['resources']['skills']], ['insightpro'])
        self.assertEqual(
            [(h['event'], h['matcher'], h['type']) for h in rep['resources']['hooks']],
            [('PostToolUse', 'Write|Edit', 'command')],
        )

        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, QODER_CONFIG_DIR=tmp, HOME=tmp)
            cfg_args = ['--config-dir', tmp]

            r_add_mp = subprocess.run(
                [QODER_BIN, *cfg_args, 'plugins', 'marketplace', 'add', str(ROOT)],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            self.assertEqual(r_add_mp.returncode, 0, r_add_mp.stderr + r_add_mp.stdout)

            r_install = subprocess.run(
                [QODER_BIN, *cfg_args, 'plugins', 'install', 'insightpro@insightpro', '--json'],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            self.assertEqual(r_install.returncode, 0, r_install.stderr + r_install.stdout)
            inst_out = json.loads(r_install.stdout)
            self.assertTrue(inst_out.get('ok'), inst_out)
            self.assertEqual(inst_out.get('version'), expected_version)

            r_list = subprocess.run(
                [QODER_BIN, *cfg_args, 'plugins', 'list', '--json'],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            self.assertEqual(r_list.returncode, 0, r_list.stderr + r_list.stdout)
            listed = json.loads(r_list.stdout)
            entry = next((p for p in listed if p.get('id') == 'insightpro@insightpro'), None)
            self.assertIsNotNone(entry, listed)
            self.assertEqual(entry.get('version'), expected_version)
            self.assertEqual(entry.get('displayName'), 'InsightPro')
            self.assertTrue((Path(entry['installPath']) / '.qoder-plugin' / 'plugin.json').is_file())

            r_skills = subprocess.run(
                [QODER_BIN, *cfg_args, 'skills', 'list', '--all'],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            self.assertEqual(r_skills.returncode, 0, r_skills.stderr + r_skills.stdout)
            self.assertIn('insightpro:insightpro', r_skills.stdout)

            r_rm_plug = subprocess.run(
                [QODER_BIN, *cfg_args, 'plugins', 'uninstall', 'insightpro@insightpro', '--json'],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            self.assertEqual(r_rm_plug.returncode, 0, r_rm_plug.stderr + r_rm_plug.stdout)

            r_rm_mp = subprocess.run(
                [QODER_BIN, *cfg_args, 'plugins', 'marketplace', 'remove', 'insightpro'],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            self.assertEqual(r_rm_mp.returncode, 0, r_rm_mp.stderr + r_rm_mp.stdout)

if __name__ == '__main__':
    unittest.main()
