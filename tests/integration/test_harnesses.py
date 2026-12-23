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
OPENCODE_BIN = shutil.which('opencode') or (
    str(ROOT / '.tmp' / 'cli-tools' / 'node_modules' / '.bin' / 'opencode')
    if (ROOT / '.tmp' / 'cli-tools' / 'node_modules' / '.bin' / 'opencode').is_file()
    else None
)
KIMI_BIN = shutil.which('kimi') or (
    str(ROOT / '.tmp' / 'cli-tools' / 'node_modules' / '.bin' / 'kimi')
    if (ROOT / '.tmp' / 'cli-tools' / 'node_modules' / '.bin' / 'kimi').is_file()
    else None
)
PI_BIN = shutil.which('pi') or (
    str(ROOT / '.tmp' / 'cli-tools-pi' / 'node_modules' / '.bin' / 'pi')
    if (ROOT / '.tmp' / 'cli-tools-pi' / 'node_modules' / '.bin' / 'pi').is_file()
    else None
)
CURSOR_AGENT_BIN = shutil.which('agent') or (
    str(ROOT / '.tmp' / 'cli-tools-cursor' / '.local' / 'bin' / 'agent')
    if (ROOT / '.tmp' / 'cli-tools-cursor' / '.local' / 'bin' / 'agent').is_file()
    else None
)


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

    @unittest.skipUnless(NODE_BIN, 'node not installed')
    def test_opencode_plugin_lib_contract(self):
        oc_root = PLUGINS / 'opencode' / 'insightpro'
        pkg = json.loads((oc_root / 'package.json').read_text(encoding='utf-8'))
        self.assertNotIn('dependencies', pkg)
        self.assertIn('@opencode/plugin', pkg.get('peerDependencies', {}))
        script = f"""
import * as lib from {json.dumps((oc_root / 'lib.js').as_uri())};
const skill = await lib.loadInsightProSkill({json.dumps(str(oc_root))});
console.log(JSON.stringify({{ id: skill.id, name: skill.name, descLen: skill.description.length, hasCli: skill.content.includes('insightpro_cli.py') }}));
"""
        proc = subprocess.run(
            [NODE_BIN, '--input-type=module', '-e', script],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        out = json.loads(proc.stdout)
        self.assertEqual(out['id'], 'insightpro')
        self.assertEqual(out['name'], 'insightpro')
        self.assertGreater(out['descLen'], 20)
        self.assertTrue(out['hasCli'])

    @unittest.skipUnless(OPENCODE_BIN and os.environ.get('INSIGHTPRO_LIVE_NEW_CLIS') == '1', 'set INSIGHTPRO_LIVE_NEW_CLIS=1 for live OpenCode server test')
    def test_opencode_live_server_registers_plugin_and_skill(self):
        import socket
        import time

        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            port = s.getsockname()[1]
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            for d in ('home', 'config/opencode', 'data', 'state', 'cache', 'ws'):
                (t / d).mkdir(parents=True, exist_ok=True)
            cfg = {'$schema': 'https://opencode.ai/config.json', 'plugins': [str(PLUGINS / 'opencode' / 'insightpro')]}
            (t / 'config/opencode/opencode.jsonc').write_text(json.dumps(cfg), encoding='utf-8')
            env = {
                'PATH': os.environ['PATH'],
                'HOME': str(t / 'home'),
                'XDG_CONFIG_HOME': str(t / 'config'),
                'XDG_DATA_HOME': str(t / 'data'),
                'XDG_STATE_HOME': str(t / 'state'),
                'XDG_CACHE_HOME': str(t / 'cache'),
                'OPENCODE_PASSWORD': 'isolated-test-password',
            }
            proc = subprocess.Popen(
                [OPENCODE_BIN, 'serve', '--hostname', '127.0.0.1', '--port', str(port)],
                cwd=str(t / 'ws'),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                base = f'http://127.0.0.1:{port}'
                found_skill = False
                for _ in range(25):
                    r = subprocess.run(
                        [OPENCODE_BIN, '--server', base, 'api', 'skill.list'],
                        cwd=str(t / 'ws'), env=env, capture_output=True, text=True, timeout=10,
                    )
                    if r.returncode == 0:
                        ids = [item.get('id') for item in json.loads(r.stdout).get('data', [])]
                        if 'insightpro' in ids:
                            found_skill = True
                            break
                    time.sleep(0.3)
                self.assertTrue(found_skill, 'insightpro skill did not register on live OpenCode v2 server')
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()

    def test_kimi_code_and_zcode_strict_contracts(self):
        import re

        expected_version = (ROOT / 'core' / 'VERSION').read_text(encoding='utf-8').strip()

        # Kimi Code manifest contract matching MoonshotAI/kimi-code parseManifest
        kimi_dir = PLUGINS / 'kimi-code' / 'insightpro'
        km = json.loads((kimi_dir / 'kimi.plugin.json').read_text(encoding='utf-8'))
        self.assertRegex(km['name'], r'^[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*(@[A-Za-z0-9_-]+)?$')
        self.assertEqual(km['version'], expected_version)
        self.assertTrue(km['skills'].startswith('./'))
        self.assertTrue((kimi_dir / km['skills'][2:] / 'insightpro' / 'SKILL.md').is_file())
        self.assertEqual(len(km['hooks']), 1)
        self.assertEqual(set(km['hooks'][0].keys()), {'event', 'matcher', 'command', 'timeout'})
        self.assertEqual(km['hooks'][0]['event'], 'PostToolUse')
        self.assertTrue(1 <= km['hooks'][0]['timeout'] <= 600)

        # ZCode contract mirroring zai-org/zcode-plugins/scripts/validate.py
        kebab_re = re.compile(r'^[a-z0-9]+(-[a-z0-9]+)*$')
        semver_re = re.compile(r'^\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?$')
        z_dir = PLUGINS / 'zcode' / 'insightpro'
        zm = json.loads((ROOT / '.zcode-plugin' / 'marketplace.json').read_text(encoding='utf-8'))
        z_entry = zm['plugins'][0]
        z_manifest = json.loads((z_dir / '.zcode-plugin' / 'plugin.json').read_text(encoding='utf-8'))
        self.assertRegex(z_entry['name'], kebab_re)
        self.assertRegex(z_entry['version'], semver_re)
        self.assertEqual(z_manifest['name'], z_entry['name'])
        self.assertEqual(z_manifest['version'], z_entry['version'])
        self.assertEqual(z_manifest['description_i18n'], z_entry['description_i18n'])
        for loc in ('en', 'zh-CN'):
            self.assertTrue(z_manifest['description_i18n'][loc].strip())
        self.assertIn(z_entry['category'], {'游戏/3D', 'developer-tools', 'productivity', 'utilities', 'guides', 'finance', 'legal', 'template', 'other'})
        self.assertNotIn('hooks', z_manifest)
        self.assertTrue((z_dir / 'hooks' / 'hooks.json').is_file())
        self.assertTrue((z_dir / 'README.md').is_file())
        self.assertTrue((z_dir / 'README_CN.md').is_file())
        file_count = 0
        total_bytes = 0
        for p in z_dir.rglob('*'):
            self.assertFalse(p.is_symlink(), str(p))
            if p.is_file():
                file_count += 1
                total_bytes += p.stat().st_size
        self.assertLessEqual(file_count, 5000)
        self.assertLessEqual(total_bytes, 256 * 1024 * 1024)

        if KIMI_BIN:
            with tempfile.TemporaryDirectory() as tmp:
                env = dict(os.environ, KIMI_CODE_HOME=tmp, HOME=tmp)
                r_doc = subprocess.run([KIMI_BIN, 'doctor'], capture_output=True, text=True, env=env, timeout=30)
                self.assertEqual(r_doc.returncode, 0, r_doc.stderr + r_doc.stdout)

    def test_infinity_mcp_server_protocol_and_artifact_security(self):
        mcp_path = PLUGINS / 'infinity' / 'insightpro' / 'mcp_server.py'
        self.assertTrue(mcp_path.is_file())
        self.assertTrue(os.access(mcp_path, os.X_OK))

        core_path = str(ROOT / 'core')
        if core_path not in sys.path:
            sys.path.insert(0, core_path)
        from insightpro_core.artifacts.store import TaskStore

        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            store = TaskStore(troot / '.insightpro' / 'tasks')
            tdir, _ = store.init_task(question='MCP artifact security test', mode='strict_single', harness='infinity')
            (tdir / 'ideas' / 'idea-1').mkdir(parents=True)
            (tdir / 'ideas' / 'idea-1' / 'v001.json').write_text(json.dumps({'title': 'Safe Idea'}), encoding='utf-8')
            outside = troot / 'secret.txt'
            outside.write_text('TOP_SECRET', encoding='utf-8')
            (tdir / 'ideas' / 'leak.json').symlink_to(outside)
            if hasattr(os, 'mkfifo'):
                os.mkfifo(tdir / 'ideas' / 'pipe.json')

            fake_tdir = troot / 'not-a-task'
            fake_tdir.mkdir()
            (fake_tdir / 'task.json').write_text('not-valid-schema', encoding='utf-8')
            (fake_tdir / 'ideas').mkdir()
            (fake_tdir / 'ideas' / 'notes.json').write_text('{"secret": 42}', encoding='utf-8')

            requests = [
                {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2024-11-05'}},
                {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
                {'jsonrpc': '2.0', 'id': 2, 'method': 'ping'},
                {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/list'},
                {
                    'jsonrpc': '2.0',
                    'id': 4,
                    'method': 'tools/call',
                    'params': {
                        'name': 'insightpro_read_task_artifact',
                        'arguments': {'task_dir': str(tdir), 'relative_path': 'ideas/idea-1/v001.json'},
                    },
                },
                {
                    'jsonrpc': '2.0',
                    'id': 5,
                    'method': 'tools/call',
                    'params': {
                        'name': 'insightpro_read_task_artifact',
                        'arguments': {'task_dir': str(tdir), 'relative_path': '../secret.txt'},
                    },
                },
                {
                    'jsonrpc': '2.0',
                    'id': 6,
                    'method': 'tools/call',
                    'params': {
                        'name': 'insightpro_read_task_artifact',
                        'arguments': {'task_dir': str(tdir), 'relative_path': 'ideas/leak.json'},
                    },
                },
                {
                    'jsonrpc': '2.0',
                    'id': 7,
                    'method': 'tools/call',
                    'params': {
                        'name': 'insightpro_read_task_artifact',
                        'arguments': {'task_dir': str(fake_tdir), 'relative_path': 'ideas/notes.json'},
                    },
                },
                {
                    'jsonrpc': '2.0',
                    'id': 8,
                    'method': 'tools/call',
                    'params': {
                        'name': 'insightpro_read_task_artifact',
                        'arguments': {'task_dir': 'relative/task', 'relative_path': 'task.json'},
                    },
                },
                {
                    'jsonrpc': '2.0',
                    'id': 9,
                    'method': 'tools/call',
                    'params': {'name': 'insightpro_nonexistent', 'arguments': {}},
                },
            ]
            if hasattr(os, 'mkfifo'):
                requests.append(
                    {
                        'jsonrpc': '2.0',
                        'id': 10,
                        'method': 'tools/call',
                        'params': {
                            'name': 'insightpro_read_task_artifact',
                            'arguments': {'task_dir': str(tdir), 'relative_path': 'ideas/pipe.json'},
                        },
                    }
                )
            stdin_data = '\n'.join(json.dumps(r) for r in requests) + '\n'
            proc = subprocess.run(
                [sys.executable, str(mcp_path)],
                input=stdin_data,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stderr, '')
            replies = {r['id']: r for r in (json.loads(line) for line in proc.stdout.splitlines() if line.strip())}
            expected_ids = [1, 2, 3, 4, 5, 6, 7, 8, 9] + ([10] if hasattr(os, 'mkfifo') else [])
            self.assertEqual(sorted(replies.keys()), expected_ids)
            expected_ver = (ROOT / 'core' / 'VERSION').read_text(encoding='utf-8').strip()
            self.assertEqual(replies[1]['result']['protocolVersion'], '2024-11-05')
            self.assertEqual(replies[1]['result']['serverInfo']['version'], expected_ver)
            self.assertEqual(replies[2]['result'], {})
            tool_names = [t['name'] for t in replies[3]['result']['tools']]
            self.assertIn('insightpro_stats', tool_names)
            self.assertIn('insightpro_read_task_artifact', tool_names)
            self.assertFalse(replies[4]['result']['isError'])
            self.assertIn('Safe Idea', replies[4]['result']['content'][0]['text'])
            for err_id in (5, 6, 7, 8, 9):
                self.assertEqual(replies[err_id]['error']['code'], -32602, f'id={err_id}: {replies[err_id]}')
            if hasattr(os, 'mkfifo'):
                self.assertTrue(replies[10]['result']['isError'])
                self.assertIn('regular file', replies[10]['result']['content'][0]['text'])

    @unittest.skipUnless(PI_BIN, 'pi CLI not installed')
    def test_pi_package_install_local_and_root(self):
        for target in (PLUGINS / 'pi' / 'insightpro', ROOT):
            with tempfile.TemporaryDirectory() as tmp:
                env = dict(os.environ, PI_CODING_AGENT_DIR=tmp, PI_OFFLINE='1')
                r_inst = subprocess.run([PI_BIN, 'install', str(target)], capture_output=True, text=True, env=env, timeout=30)
                self.assertEqual(r_inst.returncode, 0, r_inst.stderr + r_inst.stdout)
                r_list = subprocess.run([PI_BIN, 'list'], capture_output=True, text=True, env=env, timeout=30)
                self.assertEqual(r_list.returncode, 0, r_list.stderr + r_list.stdout)
                self.assertIn(str(target), r_list.stdout)

    def test_cursor_strict_plugin_and_marketplace_contract(self):
        import re

        expected_version = (ROOT / 'core' / 'VERSION').read_text(encoding='utf-8').strip()
        kebab_re = re.compile(r'^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$')
        semver_re = re.compile(
            r'^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)'
            r'(?:-((?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*))?$'
        )
        allowed_plugin_keys = {
            'name', 'displayName', 'description', 'version', 'minClientVersions',
            'author', 'publisher', 'homepage', 'repository', 'license', 'logo',
            'keywords', 'category', 'tags', 'commands', 'agents', 'skills', 'rules',
            'hooks', 'variables', 'mcpServers',
        }
        mp = json.loads((ROOT / '.cursor-plugin' / 'marketplace.json').read_text(encoding='utf-8'))
        self.assertLessEqual(set(mp.keys()), {'name', 'owner', 'metadata', 'plugins'})
        self.assertIn('name', mp)
        self.assertEqual(set(mp['owner'].keys()), {'name'})
        entry = mp['plugins'][0]
        self.assertLessEqual(set(entry.keys()), {'name', 'source', 'description', 'minClientVersions'})
        self.assertRegex(entry['name'], kebab_re)
        plugin_dir = ROOT / entry['source']
        pm = json.loads((plugin_dir / '.cursor-plugin' / 'plugin.json').read_text(encoding='utf-8'))
        self.assertLessEqual(set(pm.keys()), allowed_plugin_keys)
        self.assertEqual(pm['name'], entry['name'])
        self.assertRegex(pm['version'], semver_re)
        self.assertEqual(pm['version'], expected_version)
        self.assertEqual(set(pm['author'].keys()), {'name'})
        self.assertTrue((plugin_dir / 'skills' / 'insightpro' / 'SKILL.md').is_file())
        rule_text = (plugin_dir / 'rules' / 'insightpro.mdc').read_text(encoding='utf-8')
        self.assertTrue(rule_text.startswith('---\n'))
        self.assertIn('alwaysApply: false', rule_text)
        hooks_cfg = json.loads((plugin_dir / 'hooks' / 'hooks.json').read_text(encoding='utf-8'))
        self.assertEqual(hooks_cfg['version'], 1)
        self.assertIn('afterFileEdit', hooks_cfg['hooks'])
        if CURSOR_AGENT_BIN:
            with tempfile.TemporaryDirectory() as tmp:
                r_ver = subprocess.run([CURSOR_AGENT_BIN, '--version'], capture_output=True, text=True, env=dict(os.environ, HOME=tmp), timeout=30)
                self.assertEqual(r_ver.returncode, 0, r_ver.stderr + r_ver.stdout)
                self.assertTrue(r_ver.stdout.strip())

if __name__ == '__main__':
    unittest.main()
