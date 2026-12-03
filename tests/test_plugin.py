#!/usr/bin/env python3
"""Checks for the InsightPro plugin. Offline by default; set INSIGHTPRO_LIVE=1 to also hit the public API.

Run: python3 -m unittest discover -s tests -v
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = ROOT / 'plugins' / 'insightpro'
SKILLS = ['find-domain', 'search', 'ideate', 'multi', 'team']
CLIENT = ROOT / 'src' / 'insightpro.py'
sys.path.insert(0, str(ROOT / 'tools'))
sys.path.insert(0, str(ROOT / 'src'))


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def frontmatter(path):
    text = Path(path).read_text(encoding='utf-8')
    m = re.match(r'^---\n(.*?)\n---\n', text, re.S)
    assert m, f'{path}: no YAML frontmatter'
    fields = {}
    for line in m.group(1).splitlines():
        key, _, value = line.partition(':')
        fields[key.strip()] = value.strip().strip('"')
    return fields, text[m.end():]


class Layout(unittest.TestCase):
    def test_manifests_agree(self):
        claude = json.loads((PLUGIN / '.claude-plugin' / 'plugin.json').read_text())
        codex = json.loads((PLUGIN / '.codex-plugin' / 'plugin.json').read_text())
        self.assertEqual(claude['name'], 'insightpro')
        self.assertEqual(claude['name'], codex['name'])
        self.assertEqual(claude['version'], codex['version'])
        self.assertEqual(claude['description'], codex['description'])
        self.assertEqual(codex['skills'], './skills/')

    def test_marketplaces_point_at_plugin(self):
        cm = json.loads((ROOT / '.claude-plugin' / 'marketplace.json').read_text())
        xm = json.loads((ROOT / '.agents' / 'plugins' / 'marketplace.json').read_text())
        self.assertEqual(cm['plugins'][0]['source'], './plugins/insightpro')
        self.assertEqual(xm['plugins'][0]['source']['path'], './plugins/insightpro')
        self.assertTrue((ROOT / cm['plugins'][0]['source']).is_dir())

    def test_client_copies_identical(self):
        for skill in SKILLS:
            copy = PLUGIN / 'skills' / skill / 'scripts' / 'insightpro.py'
            self.assertEqual(sha(copy), sha(CLIENT), f'{copy} differs from src/insightpro.py; run tools/sync_client.sh')
            self.assertTrue(os.access(copy, os.X_OK), f'{copy} is not executable')

    def test_skills_frontmatter(self):
        for skill in SKILLS:
            fields, body = frontmatter(PLUGIN / 'skills' / skill / 'SKILL.md')
            self.assertEqual(fields.get('name'), skill)
            desc = fields.get('description', '')
            self.assertTrue(desc.startswith('InsightPro:'), skill)
            self.assertLess(len(desc), 1024, f'{skill}: description too long')
            self.assertLess(len(body.splitlines()), 500, f'{skill}: SKILL.md over 500 lines')
        for skill in ('ideate', 'multi', 'team'):
            fields, _ = frontmatter(PLUGIN / 'skills' / skill / 'SKILL.md')
            self.assertEqual(fields.get('disable-model-invocation'), 'true', skill)

    def test_no_old_service_hosts(self):
        for path in PLUGIN.rglob('*'):
            if path.is_file() and path.suffix in {'.md', '.py', '.json'}:
                self.assertNotIn('xiaoaojianghu', path.read_text(encoding='utf-8', errors='replace'), str(path))

    def test_vendored_tools_identical(self):
        for skill in ('multi', 'team'):
            for name in ('web_search.py', 'library_client.py'):
                self.assertEqual(sha(PLUGIN / 'skills' / skill / 'scripts' / name),
                                 sha(PLUGIN / 'skills' / 'ideate' / 'scripts' / name), f'{skill}/{name}')

    def test_team_copies_identical(self):
        m, t = PLUGIN / 'skills' / 'multi', PLUGIN / 'skills' / 'team'
        self.assertEqual(sha(t / 'scripts' / 'multi.py'), sha(m / 'scripts' / 'multi.py'), 'run tools/sync_client.sh')
        for ref in (m / 'references').glob('*.md'):
            self.assertEqual(sha(t / 'references' / ref.name), sha(ref), ref.name)

    def test_author_subagent(self):
        fields, body = frontmatter(PLUGIN / 'agents' / 'author.md')
        self.assertEqual(fields.get('name'), 'author')
        tools = [t.strip() for t in fields.get('tools', '').split(',')]
        self.assertIn('Bash', tools); self.assertIn('WebSearch', tools)
        self.assertNotIn('Agent', tools); self.assertNotIn('Task', tools); self.assertNotIn('SendMessage', tools)
        self.assertIn('task file', body)

    def test_research_prompt_is_regenerated(self):
        import build_research_prompt as brp
        built = brp.build(brp.SRC.read_text(encoding='utf-8'))
        self.assertEqual(built, brp.DST.read_text(encoding='utf-8'),
                         'research_prompt.md is stale; run tools/build_research_prompt.py')
        for placeholder in ('{current_date}', '{user_question}', '{run_dir}'):
            self.assertIn(placeholder, built)
        self.assertNotIn('raw.githubusercontent.com', built)
        self.assertNotIn('{api_base}', built)


class Deliverables(unittest.TestCase):
    def run_check(self, files):
        with tempfile.TemporaryDirectory() as tmp:
            for name, content in files.items():
                Path(tmp, name).write_text(content, encoding='utf-8')
            script = PLUGIN / 'skills' / 'ideate' / 'scripts' / 'check_deliverables.py'
            return subprocess.run([sys.executable, str(script), tmp], capture_output=True, text=True)

    def test_complete_run_passes(self):
        work = {k: 'x' for k in ['title', 'url', 'read_depth', 'source_location', 'overlap', 'difference']}
        novelty = {k: 'x' for k in ['search_queries', 'closest_work', 'already_done_test', 'remaining_contribution',
                                    'unresolved_risks', 'final_search', 'closest_outside_library',
                                    'library_web_crosscheck']}
        idea = {k: 'x' for k in ['title', 'problem', 'mechanism', 'experiment', 'failure_conditions',
                                 'scientific_potential']}
        idea.update(previous_work=[work, work, work], novelty_check=novelty)
        r = self.run_check({'IDEAS.json': json.dumps([idea]), 'IDEA.md': '# idea',
                            'SEARCH_LOG.md': '## Opening survey\n## Final search\n'})
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_incomplete_run_fails(self):
        r = self.run_check({'IDEAS.json': json.dumps([{'title': 'x'}, {'title': 'y'}])})
        self.assertEqual(r.returncode, 1)
        self.assertIn('exactly 1', r.stdout)
        self.assertIn('IDEA.md is missing', r.stdout)


class ClientOffline(unittest.TestCase):
    def test_help_and_bad_args(self):
        r = subprocess.run([sys.executable, str(CLIENT), '--help'], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)
        for cmd in ['domains', 'names', 'domain', 'entries', 'semantic', 'search', 'entry', 'paper', 'papers', 'stats']:
            self.assertIn(cmd, r.stdout)
        r = subprocess.run([sys.executable, str(CLIENT), 'paper', 'not-an-id'], capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn('Check the id', r.stderr)

    def test_unreachable_service_is_reported(self):
        r = subprocess.run([sys.executable, str(CLIENT), 'stats', '--base', 'http://127.0.0.1:9', '--timeout', '2'],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn('temporarily unavailable', r.stderr)

    def test_entry_formatting(self):
        import insightpro
        text = insightpro.fmt_entry({'id': 'd-I0001', 'kind': 'insight', 'unit': 'd', 'statement': 's ' * 300,
                                     'mechanism': 'm', 'paper_count': 3,
                                     'techniques': [{'name': 'A'}, {'name': 'B'}]}, 80)
        self.assertIn('[insight] d-I0001  (3 supporting papers)', text)
        self.assertIn('techniques: A, B', text)
        self.assertTrue(all(len(line) <= 95 for line in text.splitlines()))


@unittest.skipUnless(os.environ.get('INSIGHTPRO_LIVE') == '1', 'set INSIGHTPRO_LIVE=1 for live API checks')
class ClientLive(unittest.TestCase):
    def run_client(self, *args):
        r = subprocess.run([sys.executable, str(CLIENT), *args], capture_output=True, text=True, timeout=180)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_stats(self):
        self.assertIn('856 domains', self.run_client('stats'))

    def test_domains_by_meaning(self):
        out = self.run_client('domains', 'early exit adaptive computation stop reasoning when confident', '--limit', '3')
        self.assertIn('adaptive-compute-termination', out)

    def test_domain_entry_paper_chain(self):
        out = self.run_client('domain', 'knowledge-distillation', '--limit', '2')
        entry = re.search(r'\[(?:insight|problem)\] (knowledge-distillation-[IP]\d+)', out).group(1)
        out = self.run_client('entry', entry, '--members', '1')
        paper = re.search(r'supporting papers \(\d+\): (\d+)', out).group(1)
        self.assertIn(f'[{paper}]', self.run_client('paper', paper))

    def test_arxiv_lookup(self):
        self.assertIn('[203336]', self.run_client('paper', 'arXiv:2605.07865'))


if __name__ == '__main__':
    unittest.main()
