#!/usr/bin/env python3
"""Tests for the multi skill's orchestrator (offline: a fake engine and stub CLIs stand in for real agents)."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKILL = ROOT / 'plugins' / 'insightpro' / 'skills' / 'multi'
MULTI = SKILL / 'scripts' / 'multi.py'
sys.path.insert(0, str(SKILL / 'scripts'))
sys.path.insert(0, str(ROOT / 'tools'))
import multi  # noqa: E402

QUESTION = 'make LLM reasoning stop early once the answer is confident'
DOMAIN = ['--domain', 'adaptive-compute-termination', '--domain-name', 'Adaptive computation']


def run_cli(*args, env=None):
    e = dict(os.environ)
    e.pop('INSIGHTPRO_FAKE_FAIL_ONCE', None); e.pop('INSIGHTPRO_FAKE_CRASH', None)
    e.update(env or {})
    return subprocess.run([sys.executable, str(MULTI), *args], capture_output=True, text=True, env=e, timeout=120)


class Templates(unittest.TestCase):
    def test_templates_are_regenerated(self):
        import build_multi_prompts as b
        for name, text in b.build_all().items():
            self.assertEqual(text, (SKILL / 'references' / name).read_text(encoding='utf-8'),
                             f'{name} is stale; run tools/build_multi_prompts.py')

    def test_followups_match_originals_with_defaults(self):
        import build_multi_prompts as b
        for name in ('discuss', 'respond', 'select'):
            tpl = multi.template(name)
            got = tpl.format(n_authors=6, n_total=30, n_peers=5, n_own=5, work='/work',
                             author='{author}', own='{own}', domain='{domain}', top=5,
                             order_rest='Order the other four by your recommendation. ')
            want = (ROOT / 'tools' / 'multi_sources' / f'{name}.md').read_text(encoding='utf-8')
            want = want.replace(b.OLD_CHANNEL, b.NEW_CHANNEL).replace('{{', '{').replace('}}', '}')
            self.assertEqual(got, want, name)

    def test_generation_rendering(self):
        cfg = {'date': '2026-12-03', 'question': QUESTION, 'domain': 'd-id', 'domain_name': 'D name',
               'cards': 4, 'authors': 3}
        text = multi.render(cfg, 'generate', Path('/w'))
        for token in ('{current_date}', '{user_question}', '{domain_name}', '{domain_id}', '{n_cards}', '{n_authors}',
                      '{api_base}', 'raw.githubusercontent.com', 'Top1'):
            self.assertNotIn(token, text)
        self.assertIn('submit 4 research ideas', text)
        self.assertIn('JSON array of length exactly 4', text)
        self.assertIn('D name (d-id)', text)
        self.assertIn(QUESTION, text)
        self.assertIn('tools/web_search.py search', text)

    def test_followup_rendering(self):
        cfg = {'authors': 3, 'cards': 2, 'domain': 'd', 'domain_name': 'D'}
        text = multi.render(cfg, 'respond', Path('/runs/x/authors/author-02/work'), 'author-02', ['c-003', 'c-004'])
        self.assertIn('The discussion of all 3 original authors is in /runs/x/authors/author-02/work/debate/discussions.json', text)
        self.assertIn('the 6 frozen original cards', text)
        self.assertIn('Your 2 cards are c-003, c-004.', text)
        self.assertIn('each of the other 2 critics', text)
        self.assertIn('Knowledge channels for this group (web version)', text)
        self.assertNotIn('/work/', text.replace('/authors/author-02/work/', '/'))


class Pipeline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.run_dir = Path(self.tmp.name) / 'run'

    def tearDown(self):
        for p in Path(self.tmp.name).rglob('*'):
            if p.is_file():
                p.chmod(stat.S_IWUSR | stat.S_IRUSR)
        self.tmp.cleanup()

    def start(self, env=None, authors='3', cards='2'):
        return run_cli('start', '--question', QUESTION, *DOMAIN, '--engine', 'fake', '--authors', authors,
                       '--cards', cards, '--run-dir', str(self.run_dir), env=env)

    def test_full_run(self):
        r = self.start(env={'INSIGHTPRO_FAKE_FAIL_ONCE': 'discuss:author-02,select:selector'})
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        run = self.run_dir
        ideas = json.loads((run / 'IDEAS.json').read_text())
        self.assertEqual([i['rank'] for i in ideas], [1, 2, 3, 4, 5])
        self.assertEqual(len(json.loads((run / 'generation.json').read_text())), 6)
        self.assertTrue((run / 'SUMMARY.md').read_text().startswith('# InsightPro Multi run'))
        # frozen artifacts are read-only
        for name in ('generation.json', 'discussions.json', 'responses.json', 'final_pool.json'):
            self.assertFalse(os.access(run / name, os.W_OK), name)
        self.assertFalse(os.access(run / 'authors/author-01/work/out/IDEAS.json', os.W_OK))
        # each author's later turns continue its generation session; the selector uses a new one
        sessions = set()
        for a in ('author-01', 'author-02', 'author-03'):
            gen = json.loads((run / f'authors/{a}/generate/accepted.json').read_text())['session']
            for phase in ('discuss', 'respond'):
                self.assertEqual(json.loads((run / f'authors/{a}/{phase}/accepted.json').read_text())['session'], gen)
            sessions.add(gen)
        sel = json.loads((run / 'selector/select/accepted.json').read_text())['session']
        self.assertNotIn(sel, sessions)
        # retries happened in the same session with the located error in the prompt
        prompt2 = (run / 'authors/author-02/discuss/attempt-02/prompt.md').read_text()
        self.assertTrue(prompt2.startswith(multi.FIX_PREFIX))
        self.assertTrue((run / 'selector/select/attempt-02').is_dir())
        # tools were copied into every workspace
        for w in ('authors/author-01/work', 'selector/work'):
            for t in multi.TOOL_FILES:
                self.assertTrue((run / w / 'tools' / t).is_file())

    def test_run_keeps_its_template_snapshot(self):
        self.assertEqual(self.start().returncode, 0)
        snap = self.run_dir / 'templates' / 'select.md'
        self.assertTrue(snap.is_file())
        snap.chmod(0o644)
        snap.write_text(snap.read_text().replace('select a Top{top}', 'SNAPSHOT-MARKER Top{top}'))
        r = run_cli('prompt', '--run-dir', str(self.run_dir), '--phase', 'select')
        self.assertIn('SNAPSHOT-MARKER Top5', r.stdout)

    def test_crash_then_resume(self):
        r = self.start(env={'INSIGHTPRO_FAKE_CRASH': 'respond:author-03'})
        self.assertNotEqual(r.returncode, 0)
        st = json.loads((self.run_dir / 'state.json').read_text())
        self.assertEqual(st['status'], 'needs_attention')
        self.assertEqual(st['stages'], {'generate': 'completed', 'discuss': 'completed'})
        s = run_cli('status', '--run-dir', str(self.run_dir))
        self.assertIn('needs_attention', s.stdout)
        r = run_cli('resume', '--run-dir', str(self.run_dir))
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertTrue((self.run_dir / 'IDEAS.json').exists())
        # finished authors were not re-run
        self.assertEqual(len(list((self.run_dir / 'authors/author-01/respond').glob('attempt-*'))), 1)

    def test_rejects_too_few_cards(self):
        r = self.start(authors='2', cards='2')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('--top 5 needs at least 5 cards', r.stderr)
        r = self.start(authors='1', cards='5')
        self.assertIn('at least 2 authors', r.stderr)

    def test_parallel_mode(self):
        r = run_cli('start', '--question', QUESTION, *DOMAIN, '--engine', 'fake', '--mode', 'parallel',
                    '--authors', '1', '--cards', '3', '--run-dir', str(self.run_dir))
        self.assertEqual(r.returncode, 0, r.stderr)
        ideas = json.loads((self.run_dir / 'IDEAS.json').read_text())
        self.assertEqual([i['id'] for i in ideas], ['c-001', 'c-002', 'c-003'])
        self.assertFalse((self.run_dir / 'authors/author-01/discuss').exists())
        self.assertFalse((self.run_dir / 'selector').exists())
        prompt = (self.run_dir / 'authors/author-01/generate/attempt-01/prompt.md').read_text()
        self.assertIn('you are the only author of this round', prompt)
        self.assertIn('JSON array of length exactly 3', prompt)

    def test_top_k(self):
        r = run_cli('start', '--question', QUESTION, *DOMAIN, '--engine', 'fake', '--authors', '3', '--cards', '2',
                    '--top', '3', '--run-dir', str(self.run_dir))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([i['rank'] for i in json.loads((self.run_dir / 'IDEAS.json').read_text())], [1, 2, 3])
        prompt = (self.run_dir / 'selector/select/attempt-01/prompt.md').read_text()
        self.assertIn('select a Top3 of research value', prompt)
        self.assertIn('3 distinct active card IDs, with rank strictly 1 to 3.', prompt)
        self.assertIn('Order the other two by your recommendation.', prompt)

    def test_team_prepare_and_collect(self):
        r = run_cli('team-prepare', '--question', QUESTION, *DOMAIN, '--authors', '2', '--cards', '2',
                    '--run-dir', str(self.run_dir))
        self.assertEqual(r.returncode, 0, r.stderr)
        info = json.loads(r.stdout)
        self.assertEqual([a['author'] for a in info['authors']], ['author-01', 'author-02'])
        task = Path(info['authors'][0]['task_file']).read_text()
        self.assertIn(f'cd {info["authors"][0]["work_dir"]} && ', task)
        self.assertIn('you are one of 2 authors', task)
        self.assertTrue((Path(info['authors'][0]['work_dir']) / 'tools' / 'web_search.py').is_file())
        r = run_cli('team-collect', '--run-dir', str(self.run_dir))
        self.assertEqual(r.returncode, 1)
        self.assertEqual(sorted(json.loads(r.stdout)['problems']), ['author-01', 'author-02'])
        for a in info['authors']:
            out = Path(a['work_dir']) / 'out'
            multi.save(out / 'IDEAS.json', [multi.FakeEngine.idea(a['author'] + str(i)) for i in range(2)])
            (out / 'IDEA.md').write_text('x'); (out / 'SEARCH_LOG.md').write_text('x')
        r = run_cli('team-collect', '--run-dir', str(self.run_dir))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout)['count'], 4)
        self.assertIn('team runs are driven', run_cli('resume', '--run-dir', str(self.run_dir)).stderr)

    def test_refuses_existing_run(self):
        self.assertEqual(self.start().returncode, 0)
        r = self.start()
        self.assertIn('already has a run', r.stderr)


IDEA = multi.FakeEngine.idea('x')
POOL = [{'card_id': f'c-00{i}', 'author': f'author-0{(i + 1) // 2}', 'idea': dict(IDEA, title=f't{i}')}
        for i in range(1, 7)]


class Usage(unittest.TestCase):
    def test_cumulative_costs_counted_once_per_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = Path(tmp)
            for path, session, cost in (('authors/a1/generate/attempt-01', 's1', 4.0),
                                        ('authors/a1/discuss/attempt-01', 's1', 4.5),
                                        ('authors/a1/discuss/attempt-02', 's1', 4.6),
                                        ('authors/a2/generate/attempt-01', 's2', 3.0),
                                        ('selector/select/attempt-01', 's3', 1.0)):
                multi.save(r / path / 'result.json', {'session': session, 'cost_usd': cost,
                                                     'usage': {'output_tokens': int(cost * 10)}})
            u = multi.usage_report(r)
            self.assertEqual(u['sessions'], 3)
            self.assertAlmostEqual(u['cost_usd'], 8.6)
            self.assertEqual(u['tokens']['output_tokens'], 46 + 30 + 10)


class Validators(unittest.TestCase):
    authors = ['author-01', 'author-02', 'author-03']
    idea = IDEA
    pool = POOL

    def test_discussion(self):
        good = {'author': 'author-01', 'peer_notes': [
            {'peer': 'author-02', 'card_ids': ['c-003'], 'assessment': 'a', 'suggestion': 's'},
            {'peer': 'author-03', 'card_ids': ['c-005'], 'assessment': 'a', 'suggestion': 's'}]}
        multi.validate_discussion(good, 'author-01', self.pool, self.authors)
        bad = json.loads(json.dumps(good)); bad['peer_notes'][1]['card_ids'] = ['c-001']
        with self.assertRaisesRegex(ValueError, 'do not belong'):
            multi.validate_discussion(bad, 'author-01', self.pool, self.authors)
        bad = json.loads(json.dumps(good)); bad['peer_notes'].pop()
        with self.assertRaisesRegex(ValueError, 'cover each'):
            multi.validate_discussion(bad, 'author-01', self.pool, self.authors)
        # one note per card is accepted and folded into one entry per peer
        split = json.loads(json.dumps(good))
        split['peer_notes'].append({'peer': 'author-02', 'card_ids': ['c-004'], 'assessment': 'b', 'suggestion': 't'})
        multi.validate_discussion(split, 'author-01', self.pool, self.authors)
        merged = multi.merge_peer_notes(split)['peer_notes']
        self.assertEqual(len(merged), 2)
        a2 = [n for n in merged if n['peer'] == 'author-02'][0]
        self.assertEqual(a2['card_ids'], ['c-003', 'c-004'])
        self.assertEqual(a2['assessment'], 'a\n\nb')

    def test_response(self):
        own = [c for c in self.pool if c['author'] == 'author-01']
        good = {'author': 'author-01', 'responses': [{'critic': 'author-02', 'response': 'r'},
                                                     {'critic': 'author-03', 'response': 'r'}],
                'decisions': [{'card_id': c['card_id'], 'action': 'retain', 'reason': 'ok', 'idea': c['idea']} for c in own]}
        multi.validate_response(good, 'author-01', self.pool, self.authors)
        bad = json.loads(json.dumps(good)); bad['decisions'][0]['idea']['title'] = 'changed'
        with self.assertRaisesRegex(ValueError, 'identical'):
            multi.validate_response(bad, 'author-01', self.pool, self.authors)
        bad = json.loads(json.dumps(good)); bad['decisions'][0].update(action='revise', idea={'title': 'only a title'})
        with self.assertRaisesRegex(ValueError, 'revised'):
            multi.validate_response(bad, 'author-01', self.pool, self.authors)

    def test_selection(self):
        ids = [c['card_id'] for c in self.pool]
        good = {'top5': [{'rank': i + 1, 'card': ids[i], 'reason': 'r'} for i in range(5)]}
        multi.validate_selection(good, ids)
        bad = json.loads(json.dumps(good)); bad['top5'][4]['card'] = ids[0]
        with self.assertRaisesRegex(ValueError, 'distinct'):
            multi.validate_selection(bad, ids)
        three = {'top5': good['top5'][:3]}
        multi.validate_selection(three, ids, top=3)
        with self.assertRaisesRegex(ValueError, 'exactly 5'):
            multi.validate_selection(three, ids)

    def test_generation(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            multi.save(out / 'IDEAS.json', [self.idea, {'title': 'incomplete'}])
            with self.assertRaisesRegex(ValueError, 'idea 2'):
                multi.validate_generation(out, 2)


STUB = r'''#!/usr/bin/env python3
import json, sys, os
argv = sys.argv[1:]
prompt = sys.stdin.read()
with open(os.environ['STUB_LOG'], 'a') as f:
    f.write(json.dumps({'argv': argv, 'cwd': os.getcwd(), 'prompt_head': prompt[:40],
                        'claudecode': os.environ.get('CLAUDECODE'),
                        'host_session': os.environ.get('CLAUDE_CODE_SESSION_ID'),
                        'base_url': os.environ.get('ANTHROPIC_BASE_URL'),
                        'has_key': os.environ.get('ANTHROPIC_API_KEY') == 'sk-test-secret',
                        'config_dir': os.environ.get('CLAUDE_CONFIG_DIR')}) + '\n')
if os.path.basename(sys.argv[0]) == 'claude':
    sid = argv[argv.index('--session-id') + 1] if '--session-id' in argv else argv[argv.index('--resume') + 1]
    print(json.dumps({'type': 'result', 'is_error': False, 'session_id': sid, 'total_cost_usd': 0.5, 'result': 'done'}))
else:
    tid = argv[argv.index('resume') + 1] if 'resume' in argv else '11111111-2222-3333-4444-555555555555'
    print(json.dumps({'type': 'thread.started', 'thread_id': tid}))
    print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'done'}}))
    print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 10}}))
'''


class Engines(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        for name in ('claude', 'codex'):
            (d / name).write_text(STUB)
            (d / name).chmod(0o755)
        self.log = d / 'calls.jsonl'
        os.environ['STUB_LOG'] = str(self.log)
        os.environ['CLAUDECODE'] = '1'
        os.environ['CLAUDE_CODE_SESSION_ID'] = 'host-session'
        os.environ['CLAUDE_CODE_ENTRYPOINT'] = 'desktop'
        os.environ['ANTHROPIC_BASE_URL'] = 'http://host-proxy'
        self.d = d

    def tearDown(self):
        for k in ('STUB_LOG', 'CLAUDECODE', 'CLAUDE_CODE_SESSION_ID', 'CLAUDE_CODE_ENTRYPOINT', 'ANTHROPIC_BASE_URL'):
            os.environ.pop(k, None)
        self.tmp.cleanup()

    def calls(self):
        return [json.loads(l) for l in self.log.read_text().splitlines()]

    def test_claude_commands(self):
        eng = multi.ClaudeEngine({'engine_options': {'bin': str(self.d / 'claude'), 'model': 'sonnet',
                                                     'effort': 'high', 'max_budget_usd': 3}})
        sid = eng.new_session()
        r1 = eng.run('generate prompt', self.d, sid, False, {}, self.d / 'l.log', 30)
        r2 = eng.run('discuss prompt', self.d, sid, True, {}, self.d / 'l.log', 30)
        self.assertTrue(r1['ok'] and r2['ok'])
        self.assertEqual(r1['session'], sid); self.assertEqual(r1['cost_usd'], 0.5)
        first, second = self.calls()
        a = first['argv']
        self.assertEqual(a[:4], ['-p', '--output-format', 'stream-json', '--verbose'])
        self.assertIn('--session-id', a); self.assertNotIn('--resume', a)
        self.assertIn('--resume', second['argv']); self.assertNotIn('--session-id', second['argv'])
        for flag, val in (('--model', 'sonnet'), ('--effort', 'high'), ('--max-budget-usd', '3'),
                          ('--permission-mode', 'acceptEdits')):
            self.assertEqual(a[a.index(flag) + 1], val)
        self.assertIn('Agent', a[a.index('--disallowedTools'):])
        self.assertIn('WebSearch', a[a.index('--allowedTools'):a.index('--disallowedTools')])
        self.assertIsNone(first['claudecode'], 'CLAUDECODE must be removed for the nested CLI')
        self.assertIsNone(first['host_session'])
        self.assertIsNone(first['base_url'], 'the host gateway must not leak into the child')
        self.assertEqual(first['prompt_head'], 'generate prompt')

    def test_claude_credentials_and_isolation(self):
        key = self.d / 'key'
        key.write_text('sk-test-secret\n')
        opts = {'bin': str(self.d / 'claude'), 'env': {'ANTHROPIC_BASE_URL': 'https://gw.example'},
                'secret_env': {'ANTHROPIC_API_KEY': str(key)}, 'isolate_config': True}
        eng = multi.ClaudeEngine({'engine_options': opts}, root=self.d / 'run')
        self.assertTrue(eng.run('p', self.d, eng.new_session(), False, {}, self.d / 'l.log', 30)['ok'])
        call = self.calls()[0]
        self.assertEqual(call['base_url'], 'https://gw.example')
        self.assertTrue(call['has_key'])
        self.assertEqual(call['config_dir'], str(self.d / 'run' / '.agent-config' / 'claude'))
        self.assertNotIn('sk-test-secret', (self.d / 'l.log').read_text())

    def test_secret_value_not_stored(self):
        key = self.d / 'key'
        key.write_text('sk-test-secret')
        run = self.d / 'r'
        r = run_cli('start', '--question', QUESTION, *DOMAIN, '--engine', 'fake', '--authors', '3', '--cards', '2',
                    '--run-dir', str(run), '--secret-env', f'ANTHROPIC_API_KEY={key}', '--env', 'A=B')
        self.assertEqual(r.returncode, 0, r.stderr)
        cfg = (run / 'config.json').read_text()
        self.assertNotIn('sk-test-secret', cfg)
        self.assertIn(str(key), cfg)
        for p in run.rglob('*'):
            if p.is_file():
                p.chmod(0o644)

    def test_codex_commands(self):
        eng = multi.CodexEngine({'engine_options': {'bin': str(self.d / 'codex'), 'model': 'gpt-x', 'effort': 'low'}})
        r1 = eng.run('generate prompt', self.d, None, False, {}, self.d / 'l.log', 30)
        self.assertTrue(r1['ok'])
        tid = r1['session']
        r2 = eng.run('discuss prompt', self.d, tid, True, {}, self.d / 'l.log', 30)
        self.assertEqual(r2['session'], tid)
        first, second = self.calls()
        a = first['argv']
        self.assertEqual(a[:2], ['exec', '--json'])
        self.assertEqual(a[a.index('-s') + 1], 'workspace-write')
        self.assertIn('sandbox_workspace_write.network_access=true', a)
        self.assertIn('web_search="live"', a)
        self.assertEqual(a[a.index('-m') + 1], 'gpt-x')
        self.assertEqual(a[-1], '-'); self.assertNotIn('resume', a)
        b = second['argv']
        self.assertEqual(b[-3:], ['resume', tid, '-'])
        self.assertLess(b.index('-s'), b.index('resume'))


if __name__ == '__main__':
    unittest.main()
