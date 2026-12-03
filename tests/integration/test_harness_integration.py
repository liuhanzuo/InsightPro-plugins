#!/usr/bin/env python3
"""Cross-harness manifest validation, isolated install checks, and opt-in bridge simulation."""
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


def _resolve_cli(name, fallback=None):
    if fallback and Path(fallback).is_file():
        return str(fallback)
    return shutil.which(name)


AGY_BIN = _resolve_cli('agy')
CODEX_BIN = _resolve_cli('codex')
CLAUDE_BIN = _resolve_cli('claude', '/opt/homebrew/bin/claude')
DSH_BIN = _resolve_cli('dsh', '/opt/homebrew/bin/dsh')
NODE_BIN = _resolve_cli('node')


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
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ('http_proxy', 'https_proxy', 'HTTP_PROXY', 'HTTPS_PROXY', 'all_proxy', 'ALL_PROXY')
        }
        proc = subprocess.run(
            [AGY_BIN, 'plugin', 'validate', str(ROOT / '.antigravity-plugin' / 'marketplace.json'), '--strict', '--json'],
            capture_output=True,
            text=True,
            env=clean_env,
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
        env = dict(os.environ, CMUX_CLAUDE_INTEGRATION_DISABLED='1')
        for target in (str(PLUGINS / 'claude-code' / 'insightpro'), str(ROOT)):
            proc = subprocess.run(
                [CLAUDE_BIN, 'plugin', 'validate', target],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, f'{target}: {proc.stderr}\n{proc.stdout}')
            self.assertIn('Validation passed', proc.stdout)

    @unittest.skipUnless(DSH_BIN, 'dsh CLI not installed')
    def test_dsh_isolated_plugin_add_and_dump_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, DSH_HOME=tmp, HOME=tmp)
            r_add = subprocess.run(
                [DSH_BIN, 'plugin', '--profile', 'test-insightpro', 'add', str(PLUGINS / 'dsh' / 'dsh-plugin-insightpro')],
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
        bundle_js = (PLUGINS / 'dsh' / 'dsh-plugin-insightpro' / 'index.js').as_uri()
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
        market_mod = (
            Path(DSH_BIN).resolve().parents[1]
            / 'node_modules'
            / '@deepseek-ai'
            / 'dsh-plugin-market-index'
            / 'lib'
            / 'index.js'
        )
        self.assertTrue(market_mod.is_file(), f'Missing @deepseek-ai/dsh-plugin-market-index at {market_mod}')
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
            f'git+https://github.com/liuhanzuo/InsightPro-plugins.git#{mp_cfg["dshCommit"]}&path:/plugins/dsh/dsh-plugin-insightpro',
        )

    @unittest.skipUnless(
        os.environ.get('INSIGHTPRO_SIM_HARNESS') == '1' and CODEX_BIN and CLAUDE_BIN and DSH_BIN,
        'set INSIGHTPRO_SIM_HARNESS=1 with codex, claude, and dsh installed for end-to-end simulation',
    )
    def test_codex_bridge_simulated_claude_and_dsh_sessions(self):
        from tests.helpers.sim_codex_bridge import DualProtocolBridge

        with DualProtocolBridge() as bridge:
            with tempfile.TemporaryDirectory() as ws:
                ws_path = Path(ws)
                cc_home = ws_path / 'cc_home'
                cc_home.mkdir()
                # 1. Claude Code simulated direct lookup using built --plugin-dir
                cc_env = dict(
                    os.environ,
                    HOME=str(cc_home),
                    CMUX_CLAUDE_INTEGRATION_DISABLED='1',
                    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1',
                    DISABLE_TELEMETRY='1',
                    ANTHROPIC_BASE_URL=bridge.base_url,
                    ANTHROPIC_API_KEY='sim-local',
                    NO_PROXY='127.0.0.1,localhost',
                    no_proxy='127.0.0.1,localhost',
                )
                cc_proc = subprocess.run(
                    [
                        CLAUDE_BIN,
                        '--plugin-dir',
                        str((PLUGINS / 'claude-code' / 'insightpro').resolve()),
                        '--setting-sources',
                        '',
                        '--dangerously-skip-permissions',
                        '--no-session-persistence',
                        '--max-turns',
                        '5',
                        '-p',
                        'Use the insightpro skill to run `stats` via its CLI and report the live domain count concisely. Do not create a task.',
                    ],
                    cwd=str(ws_path),
                    env=cc_env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=180,
                )
                self.assertEqual(cc_proc.returncode, 0, cc_proc.stderr + cc_proc.stdout)
                self.assertIn('856', cc_proc.stdout + cc_proc.stderr)
                self.assertFalse((ws_path / '.insightpro').exists())

                # 2. DSH simulated headless direct lookup using isolated DSH_HOME + --patch
                dsh_home = ws_path / 'dsh_home'
                dsh_home.mkdir()
                dsh_env = dict(
                    os.environ,
                    DSH_HOME=str(dsh_home),
                    HOME=str(dsh_home),
                    SIM_API_KEY='sim-local',
                    NO_PROXY='127.0.0.1,localhost',
                    no_proxy='127.0.0.1,localhost',
                )
                add_r = subprocess.run(
                    [
                        DSH_BIN,
                        'plugin',
                        '--profile',
                        'headless',
                        'add',
                        str((PLUGINS / 'dsh' / 'dsh-plugin-insightpro').resolve()),
                    ],
                    env=dsh_env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(add_r.returncode, 0, add_r.stderr + add_r.stdout)

                patch_path = ws_path / 'sim_patch.yml'
                patch_path.write_text(
                    '\n'.join(
                        [
                            '- id: llm-pi-ai',
                            '  config:',
                            '    providers:',
                            '      sim-openai:',
                            '        api: openai-completions',
                            f'        baseURL: {bridge.base_url}/v1',
                            '        apiKeyEnv: SIM_API_KEY',
                            '        models:',
                            '          - id: sim-gpt',
                            '            contextWindow: 128000',
                            '            maxTokens: 4096',
                            '- id: agent-default-model',
                            '  config:',
                            '    provider: sim-openai',
                            '    model: sim-gpt',
                            '',
                        ]
                    ),
                    encoding='utf-8',
                )
                dsh_proc = subprocess.run(
                    [
                        DSH_BIN,
                        '--profile',
                        'headless',
                        '--patch',
                        str(patch_path),
                        '--approval-policy',
                        'never',
                        'Use the insightpro skill to run `stats` via its CLI and report the live domain count concisely without creating a task.',
                    ],
                    cwd=str(ws_path),
                    env=dsh_env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=180,
                )
                self.assertEqual(dsh_proc.returncode, 0, dsh_proc.stderr + dsh_proc.stdout)
                self.assertIn('856', dsh_proc.stdout + dsh_proc.stderr)


if __name__ == '__main__':
    unittest.main()
