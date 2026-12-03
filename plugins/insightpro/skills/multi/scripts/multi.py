#!/usr/bin/env python3
"""InsightPro Multi orchestrator (web version) for Claude Code and Codex.

Re-implements the InsightPro multi-author protocol (system/runtime/multi.py in Einsia/InsightPro) on top of a
command-line agent, one session per author:

  1. generate  N authors in parallel, each a fresh session in its own working folder, deliver M idea cards each
     (barrier: every author's IDEAS.json / IDEA.md / SEARCH_LOG.md validate; the N*M-card pool is frozen)
  2. discuss   each author's own session is resumed and writes feedback on every other author's cards
     (barrier: discussions frozen)
  3. respond   the same sessions answer every critic and retain / revise / withdraw each own card
     (barrier: responses and the pool of active cards frozen)
  4. select    a fresh selector session (never an author session) ranks a Top5; rank 1 is the selector Top1

Every stage is web-enabled (InsightPro API + required public literature search). Each turn gets up to three
attempts: a failed validation is sent back to the same session with the located problems. State is saved after
every step, so `resume` continues an interrupted run. Python 3.8+ standard library only.

Modes:
  multi     (default) the four stages above; the selector ranks a Top-K (--top, default 5)
  parallel  stage 1 only: N independent authors x M cards, all N*M cards delivered (no discussion, no selection)
  team      no engine: `team-prepare` lays out author folders and task files for subagents the calling agent
            spawns in its own session; `team-collect` validates their outputs and merges them

Usage:
  multi.py start  --question "..." --domain <domain_id> [--engine claude|codex] [--mode multi|parallel]
                  [--authors 6] [--cards 5] [--top 5] [--detach]
  multi.py team-prepare --question "..." --domain <domain_id> --authors N --cards M
  multi.py team-collect --run-dir <run folder>
  multi.py resume --run-dir <run folder> [--detach]
  multi.py status --run-dir <run folder>
  multi.py prompt --run-dir <run folder> --phase generate|discuss|respond|select [--author author-01]
"""
import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote
from urllib.request import Request, urlopen

HERE = Path(__file__).resolve().parent
REFS = HERE.parent / 'references'
TOOL_FILES = ['web_search.py', 'library_client.py', 'insightpro.py']
API = (os.environ.get('INSIGHTPRO_API_BASE_URL') or 'https://insightpro-api.einsia.ai').rstrip('/')
PHASES = ['generate', 'discuss', 'respond', 'select']
MAX_ATTEMPTS = 3

IDEA_FIELDS = ['title', 'problem', 'mechanism', 'previous_work', 'novelty_check', 'experiment',
               'failure_conditions', 'scientific_potential']
WORK_FIELDS = ['title', 'url', 'read_depth', 'source_location', 'overlap', 'difference']
NOVELTY_FIELDS = ['search_queries', 'closest_work', 'already_done_test', 'remaining_contribution',
                  'unresolved_risks', 'final_search', 'closest_outside_library', 'library_web_crosscheck']


# ---------------------------------------------------------------- small helpers

def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def read(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        if default is None:
            raise
        return default


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.{uuid.uuid4().hex}.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    tmp.replace(path)


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def freeze(path, value):
    """Write a JSON artifact once; later writes must be identical. Frozen files are made read-only."""
    path = Path(path)
    if path.exists():
        if read(path) != value:
            raise ValueError(f'frozen artifact changed: {path}')
        return
    save(path, value)
    path.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)


def make_readonly(path):
    path = Path(path)
    if path.is_file():
        path.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)


def slug(text, words=6):
    parts = re.findall(r'[a-z0-9]+', text.lower())
    return '-'.join(parts[:words]) or 'run'


def authors_of(cfg):
    return [f'author-{i:02d}' for i in range(1, cfg['authors'] + 1)]


def usage_report(root):
    """Spend per agent session. Both CLIs report cumulative figures for a resumed session (Claude's
    total_cost_usd and Codex's token usage include earlier turns), so take the last value per session."""
    root = Path(root)
    sessions = {}
    for f in sorted(root.glob('**/attempt-*/result.json')):
        r = read(f, {})
        key = r.get('session') or str(f.parent.parent)
        cur = sessions.setdefault(key, {'cost_usd': 0.0, 'tokens': {}})
        if r.get('cost_usd') is not None:
            cur['cost_usd'] = max(cur['cost_usd'], float(r['cost_usd']))
        for k, v in (r.get('usage') or {}).items():
            if isinstance(v, (int, float)):
                cur['tokens'][k] = max(cur['tokens'].get(k, 0), v)
    total = {'sessions': len(sessions), 'cost_usd': round(sum(v['cost_usd'] for v in sessions.values()), 2), 'tokens': {}}
    for v in sessions.values():
        for k, n in v['tokens'].items():
            total['tokens'][k] = total['tokens'].get(k, 0) + n
    return total


def usage_line(root):
    u = usage_report(root)
    parts = [f'{u["sessions"]} agent sessions']
    if u['cost_usd']:
        parts.append(f'about ${u["cost_usd"]:.2f} as reported by the CLI')
    if u['tokens']:
        parts.append(', '.join(f'{k} {v:,}' for k, v in u['tokens'].items() if v))
    return '; '.join(parts)


def log(run, message):
    line = f'[{now()}] {message}'
    print(line, flush=True)
    with open(Path(run) / 'logs' / 'orchestrator.log', 'a', encoding='utf-8') as fh:
        fh.write(line + '\n')


# ---------------------------------------------------------------- prompts

def snapshot_templates(root):
    """Copy the prompt templates into the run folder once, so a run keeps the same prompts even if the plugin is
    updated while it is running."""
    dst = Path(root) / 'templates'
    if not dst.is_dir():
        dst.mkdir(parents=True)
        for src in REFS.glob('*.md'):
            shutil.copy2(src, dst / src.name)


def template(name, root=None):
    path = Path(root) / 'templates' / f'{name}.md' if root else None
    if not path or not path.exists():
        path = REFS / f'{name}.md'
    text = path.read_text(encoding='utf-8')
    return text.split('\n', 1)[1] if text.startswith('<!--') else text


def render(cfg, phase, work, author=None, own=None, root=None):
    n = cfg['authors']
    if phase == 'generate':
        text = template('generation', root)
        note = ('you are the only author of this round' if n == 1 else
                f'you are one of {n} authors who each work in an isolated session')
        values = {'current_date': cfg['date'], 'user_question': cfg['question'], 'domain_name': cfg['domain_name'],
                  'domain_id': cfg['domain'], 'n_cards': str(cfg['cards']), 'round_note': note}
        for key, value in values.items():
            text = text.replace('{' + key + '}', value)
        return text
    common = {'n_authors': n, 'n_total': n * cfg['cards'], 'n_peers': n - 1, 'n_own': cfg['cards'],
              'work': str(work)}
    if phase == 'select':
        top = cfg.get('top', 5)
        rest = '' if top == 1 else f'Order the other {number_word(top - 1)} by your recommendation. '
        return template('select', root).format(domain=f'{cfg["domain_name"]} ({cfg["domain"]})', top=top,
                                               order_rest=rest, **common)
    return template('discuss' if phase == 'discuss' else 'respond', root).format(author=author, own=', '.join(own),
                                                                                 **common)


def number_word(n):
    words = ['zero', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine', 'ten']
    return words[n] if 0 <= n < len(words) else str(n)


FIX_PREFIX = ('Continue the current phase. Fix the following located output problems and keep the rest of the '
              'research content:\n')


# ---------------------------------------------------------------- validation

def empty(value):
    return value is None or (isinstance(value, (str, list, dict)) and len(value) == 0) or \
        (isinstance(value, str) and not value.strip())


def idea_problems(idea, label):
    if not isinstance(idea, dict):
        return [f'{label}: not a JSON object']
    out = [f'{label}: field "{f}" is missing or empty' for f in IDEA_FIELDS if empty(idea.get(f))]
    works = idea.get('previous_work')
    if isinstance(works, list):
        if len(works) < 3:
            out.append(f'{label}: previous_work lists {len(works)} works; at least 3 are required')
        for i, w in enumerate(works, 1):
            miss = [f for f in WORK_FIELDS if not isinstance(w, dict) or empty(w.get(f))]
            if miss:
                out.append(f'{label}: previous_work item {i} lacks {", ".join(miss)}')
    elif works is not None:
        out.append(f'{label}: previous_work must be a list')
    nov = idea.get('novelty_check')
    if isinstance(nov, dict):
        miss = [f for f in NOVELTY_FIELDS if empty(nov.get(f))]
        if miss:
            out.append(f'{label}: novelty_check lacks {", ".join(miss)}')
    elif nov is not None:
        out.append(f'{label}: novelty_check must be an object')
    return out


def raise_if(problems):
    if problems:
        shown = problems[:12] + ([f'... and {len(problems) - 12} more'] if len(problems) > 12 else [])
        raise ValueError('; '.join(shown))


def validate_generation(out_dir, n_cards):
    out_dir = Path(out_dir)
    problems = []
    try:
        cards = read(out_dir / 'IDEAS.json')
    except (OSError, ValueError) as exc:
        raise ValueError(f'out/IDEAS.json is missing or not valid JSON ({exc})')
    if not isinstance(cards, list) or len(cards) != n_cards:
        problems.append(f'out/IDEAS.json must be a JSON array of exactly {n_cards} ideas '
                        f'(found {len(cards) if isinstance(cards, list) else type(cards).__name__})')
    else:
        for i, idea in enumerate(cards, 1):
            problems += idea_problems(idea, f'idea {i}')
    for name in ('IDEA.md', 'SEARCH_LOG.md'):
        p = out_dir / name
        if not p.is_file() or not p.read_text(encoding='utf-8', errors='replace').strip():
            problems.append(f'out/{name} is missing or empty')
    raise_if(problems)
    return cards


def merge_peer_notes(data):
    """Authors often write one note per card; fold several notes about the same peer into one entry."""
    if not isinstance(data, dict) or not isinstance(data.get('peer_notes'), list):
        return data
    merged = {}
    for note in data['peer_notes']:
        if not isinstance(note, dict) or 'peer' not in note:
            return data  # leave malformed input to the validator
        row = merged.setdefault(note['peer'], {'peer': note['peer'], 'card_ids': [], 'assessment': [], 'suggestion': []})
        row['card_ids'] += [i for i in (note.get('card_ids') or []) if i not in row['card_ids']]
        for key in ('assessment', 'suggestion'):
            if str(note.get(key, '')).strip():
                row[key].append(str(note[key]).strip())
    notes = [dict(r, assessment='\n\n'.join(r['assessment']), suggestion='\n\n'.join(r['suggestion']))
             for r in merged.values()]
    return dict(data, peer_notes=notes)


def validate_discussion(data, author, pool, authors):
    if not isinstance(data, dict) or data.get('author') != author:
        raise ValueError(f'"author" must be "{author}"')
    data = merge_peer_notes(data)
    notes = data.get('peer_notes') or []
    peers = set(authors) - {author}
    if {n.get('peer') for n in notes if isinstance(n, dict)} != peers:
        raise ValueError(f'peer_notes must cover each of the other {len(peers)} authors: {sorted(peers)}')
    cards = {c['card_id']: c for c in pool}
    for note in notes:
        ids = note.get('card_ids') or []
        if not ids or len(ids) != len(set(ids)):
            raise ValueError(f'peer {note.get("peer")}: card_ids missing or duplicated')
        wrong = [i for i in ids if i not in cards or cards[i]['author'] != note['peer']]
        if wrong:
            raise ValueError(f'peer {note.get("peer")}: card_ids {wrong} do not belong to that author')
        if empty(note.get('assessment')) or empty(note.get('suggestion')):
            raise ValueError(f'peer {note.get("peer")}: assessment and suggestion must not be empty')


def validate_response(data, author, pool, authors):
    own = {c['card_id']: c['idea'] for c in pool if c['author'] == author}
    if not isinstance(data, dict) or data.get('author') != author:
        raise ValueError(f'"author" must be "{author}"')
    critics = set(authors) - {author}
    replies = data.get('responses') or []
    if len(replies) != len(critics) or {r.get('critic') for r in replies if isinstance(r, dict)} != critics:
        raise ValueError(f'responses must have one item for each critic: {sorted(critics)}')
    if any(empty(r.get('response')) for r in replies):
        raise ValueError('every response must be non-empty')
    decisions = data.get('decisions') or []
    if len(decisions) != len(own) or {d.get('card_id') for d in decisions if isinstance(d, dict)} != set(own):
        raise ValueError(f'decisions must cover exactly your own cards: {sorted(own)}')
    problems = []
    for d in decisions:
        cid, action, idea = d.get('card_id'), d.get('action'), d.get('idea')
        if action not in ('retain', 'revise', 'withdraw') or empty(d.get('reason')):
            problems.append(f'{cid}: action must be retain/revise/withdraw with a reason')
        elif action in ('retain', 'withdraw') and idea != own[cid]:
            problems.append(f'{cid}: for {action}, "idea" must be identical to the original card')
        elif action == 'revise':
            problems += idea_problems(idea, f'{cid} (revised)')
    raise_if(problems)


def validate_selection(data, active_ids, top=5):
    rows = (data or {}).get('top5') or []
    if len(rows) != top or [r.get('rank') for r in rows] != list(range(1, top + 1)):
        raise ValueError(f'"top5" must list exactly {top} items with rank 1 to {top} in order')
    picked = [r.get('card') for r in rows]
    if len(set(picked)) != top or not set(picked) <= set(active_ids):
        raise ValueError(f'"top5" must name {top} distinct active card ids from final_pool.json; got {picked}')
    if any(empty(r.get('reason')) for r in rows):
        raise ValueError('every top5 item needs a reason')


# ---------------------------------------------------------------- engines

HOST_PREFIXES = ('CLAUDE_CODE_', 'CLAUDE_AGENT_SDK_', 'CLAUDE_SSH_', 'CLAUDE_CHROME_')
HOST_KEYS = ('CLAUDECODE', 'CLAUDE_PID', 'CLAUDE_EFFORT')


def child_env(extra, opts=None):
    """Environment for an agent process.

    Variables that belong to the session this orchestrator was started from (Claude Code host / desktop app
    settings, session ids) are removed so the child CLI uses its own login or the credentials given with
    --env / --secret-env. Inside a Claude Code host, inherited ANTHROPIC_* settings point at the host's own
    gateway and are removed too. Secret values are read from files at run time and never logged or saved.
    """
    opts = opts or {}
    inside_host = any(k in os.environ for k in ('CLAUDE_CODE_ENTRYPOINT', 'CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST'))
    env = {k: v for k, v in os.environ.items()
           if k not in HOST_KEYS and not k.startswith(HOST_PREFIXES)
           and not (inside_host and k.startswith('ANTHROPIC_'))}
    env.update(opts.get('env') or {})
    for key, path in (opts.get('secret_env') or {}).items():
        env[key] = Path(path).expanduser().read_text(encoding='utf-8').strip()
    env.update(extra)
    return env

def stream_process(cmd, prompt, cwd, env, logf, timeout):
    """Run cmd with prompt on stdin, copying stdout to logf line by line. Returns (code, stdout, timed_out)."""
    import threading
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=logf, text=True,
                            cwd=cwd, env=env, bufsize=1)
    timed_out = []

    def watchdog():
        timed_out.append(True)
        proc.kill()
    timer = threading.Timer(timeout, watchdog)
    timer.start()
    try:
        try:
            proc.stdin.write(prompt)
            proc.stdin.close()
        except BrokenPipeError:
            pass
        lines = []
        for line in proc.stdout:
            lines.append(line)
            logf.write(line)
            logf.flush()
        code = proc.wait()
    finally:
        timer.cancel()
    return code, ''.join(lines), bool(timed_out)


class ClaudeEngine:
    name = 'claude'

    def __init__(self, cfg, root=None):
        e = cfg['engine_options']
        self.opts = e
        self.config_dir = (Path(root) / '.agent-config' / 'claude') if (root and e.get('isolate_config')) else None
        self.bin = e.get('bin') or shutil.which('claude') or 'claude'
        self.model, self.effort, self.budget = e.get('model'), e.get('effort'), e.get('max_budget_usd')
        self.mode = e.get('permission_mode') or 'acceptEdits'
        self.allowed = e.get('allowed_tools') or ['Bash', 'Read', 'Write', 'Edit', 'Glob', 'Grep', 'WebSearch',
                                                   'WebFetch', 'TodoWrite']
        self.denied = ['Agent', 'Task', 'SendMessage']

    def new_session(self):
        return str(uuid.uuid4())

    def run(self, prompt, cwd, session, resume, env, log_path, timeout, spec=None):
        cmd = [self.bin, '-p', '--output-format', 'stream-json', '--verbose', '--permission-mode', self.mode,
               '--allowedTools', *self.allowed, '--disallowedTools', *self.denied]
        if self.model:
            cmd += ['--model', self.model]
        if self.effort:
            cmd += ['--effort', self.effort]
        if self.budget:
            cmd += ['--max-budget-usd', str(self.budget)]
        cmd += ['--resume', session] if resume else ['--session-id', session]
        extra = {'BASH_DEFAULT_TIMEOUT_MS': '1800000', 'BASH_MAX_TIMEOUT_MS': '3600000',
                 'CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS': '0', **env}
        if self.config_dir:
            self.config_dir.mkdir(parents=True, exist_ok=True)
            extra['CLAUDE_CONFIG_DIR'] = str(self.config_dir)
        with open(log_path, 'a', encoding='utf-8') as logf:
            logf.write(f'\n[{now()}] $ claude -p ... ({"resume " + session if resume else "new " + session})\n')
            logf.flush()
            try:
                code, stdout, timed_out = stream_process(cmd, prompt, cwd, child_env(extra, self.opts), logf, timeout)
            except OSError as exc:
                return {'ok': False, 'session': session, 'error': f'cannot start {self.bin}: {exc}'}
        if timed_out:
            return {'ok': False, 'session': session, 'error': f'turn timed out after {timeout}s'}
        data = {}
        for line in reversed(stdout.strip().splitlines()):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get('type') == 'result':
                data = event
                break
        ok = code == 0 and bool(data) and not data.get('is_error')
        error = '' if ok else (str(data.get('result') or data.get('subtype') or '')[:500] or f'exit code {code}')
        return {'ok': ok, 'session': data.get('session_id') or session, 'cost_usd': data.get('total_cost_usd'),
                'turns': data.get('num_turns'), 'error': error, 'final': str(data.get('result', ''))[-1500:]}


class CodexEngine:
    name = 'codex'

    def __init__(self, cfg, root=None):
        e = cfg['engine_options']
        self.opts = e
        self.bin = e.get('bin') or shutil.which('codex') or 'codex'
        self.model, self.effort = e.get('model'), e.get('effort')

    def new_session(self):
        return None  # Codex assigns the thread id

    def run(self, prompt, cwd, session, resume, env, log_path, timeout, spec=None):
        cmd = [self.bin, 'exec', '--json', '--skip-git-repo-check', '-s', 'workspace-write', '-C', str(cwd),
               '-c', 'sandbox_mode="workspace-write"', '-c', 'sandbox_workspace_write.network_access=true',
               '-c', 'web_search="live"']
        if self.model:
            cmd += ['-m', self.model]
        if self.effort:
            cmd += ['-c', f'model_reasoning_effort="{self.effort}"']
        cmd += ['resume', session, '-'] if resume else ['-']
        with open(log_path, 'a', encoding='utf-8') as logf:
            logf.write(f'\n[{now()}] $ codex exec ... {"resume " + session if resume else "(new thread)"}\n')
            logf.flush()
            try:
                code, stdout, timed_out = stream_process(cmd, prompt, cwd, child_env(env, self.opts), logf, timeout)
            except OSError as exc:
                return {'ok': False, 'session': session, 'error': f'cannot start {self.bin}: {exc}'}
        if timed_out:
            return {'ok': False, 'session': session, 'error': f'turn timed out after {timeout}s'}
        thread, final, usage, errors = session, '', {}, []
        for line in stdout.splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            kind = ev.get('type')
            if kind == 'thread.started':
                thread = ev.get('thread_id') or thread
            elif kind == 'item.completed' and (ev.get('item') or {}).get('type') == 'agent_message':
                final = (ev['item'].get('text') or '')[-1500:]
            elif kind == 'turn.completed':
                usage = ev.get('usage') or usage
            elif kind in ('turn.failed', 'error'):
                errors.append(str(ev.get('error') or ev.get('message') or ev)[:300])
        ok = code == 0 and not errors and bool(thread)
        return {'ok': ok, 'session': thread, 'usage': usage, 'final': final,
                'error': '; '.join(errors) or ('' if ok else f'exit code {code}')}


class FakeEngine:
    """Deterministic stand-in used by the tests: writes valid outputs without calling a model."""
    name = 'fake'

    def __init__(self, cfg, root=None):
        self.fail_once = set(filter(None, os.environ.get('INSIGHTPRO_FAKE_FAIL_ONCE', '').split(',')))
        self.crash = set(filter(None, os.environ.get('INSIGHTPRO_FAKE_CRASH', '').split(',')))
        self.seen = set()

    def new_session(self):
        return str(uuid.uuid4())

    @staticmethod
    def idea(title):
        work = {f: f'{f} of {title}' for f in WORK_FIELDS}
        return {'title': title, 'problem': 'adaptive-compute-termination-P0001 matters because ...',
                'mechanism': 'uses adaptive-compute-termination-I0001 ...', 'previous_work': [work, work, work],
                'novelty_check': {f: f'{f} ...' for f in NOVELTY_FIELDS}, 'experiment': 'sketch',
                'failure_conditions': 'if ...', 'scientific_potential': 'conditional'}

    def run(self, prompt, cwd, session, resume, env, log_path, timeout, spec=None):
        key = f'{spec["phase"]}:{spec.get("author", "selector")}'
        if key in self.crash:
            return {'ok': False, 'session': session, 'error': 'simulated crash'}
        if key in self.fail_once and key not in self.seen:
            self.seen.add(key)
            return {'ok': True, 'session': session, 'final': 'wrote nothing (simulated failure)'}
        phase, out = spec['phase'], Path(spec['output'])
        out.parent.mkdir(parents=True, exist_ok=True)
        if phase == 'generate':
            save(out, [self.idea(f'{spec["author"]} idea {i}') for i in range(1, spec['cards'] + 1)])
            (out.parent / 'IDEA.md').write_text('# ideas\n')
            (out.parent / 'SEARCH_LOG.md').write_text('## Opening survey\n## Final search\n')
        elif phase == 'discuss':
            peers = [a for a in spec['authors'] if a != spec['author']]
            save(out, {'author': spec['author'], 'peer_notes': [
                {'peer': p, 'card_ids': [c['card_id'] for c in spec['pool'] if c['author'] == p][:1],
                 'assessment': 'concrete comment', 'suggestion': 'clarify'} for p in peers]})
        elif phase == 'respond':
            own = [c for c in spec['pool'] if c['author'] == spec['author']]
            decisions = []
            for i, c in enumerate(own):
                if i == 0:
                    decisions.append({'card_id': c['card_id'], 'action': 'revise', 'reason': 'addressed feedback',
                                      'idea': dict(c['idea'], title=c['idea']['title'] + ' (revised)')})
                else:
                    decisions.append({'card_id': c['card_id'], 'action': 'retain', 'reason': 'holds', 'idea': c['idea']})
            peers = [a for a in spec['authors'] if a != spec['author']]
            save(out, {'author': spec['author'], 'responses': [{'critic': p, 'response': 'thanks'} for p in peers],
                       'decisions': decisions})
        elif phase == 'select':
            ids = spec['active_ids'][:spec.get('top', 5)]
            save(out, {'top5': [{'rank': i + 1, 'card': cid, 'reason': 'best'} for i, cid in enumerate(ids)]})
        return {'ok': True, 'session': session, 'cost_usd': 0.0, 'final': f'{phase} done'}


ENGINES = {'claude': ClaudeEngine, 'codex': CodexEngine, 'fake': FakeEngine}


def detect_engine():
    if os.environ.get('CLAUDECODE') or os.environ.get('CLAUDE_CODE_ENTRYPOINT'):
        return 'claude'
    if any(k.startswith('CODEX_') for k in os.environ):
        return 'codex'
    return 'claude' if shutil.which('claude') else 'codex'


# ---------------------------------------------------------------- run folder

def prepare_workspace(work):
    work = Path(work)
    for sub in ('out', 'debate', 'tools'):
        (work / sub).mkdir(parents=True, exist_ok=True)
    for name in TOOL_FILES:
        target = work / 'tools' / name
        if not target.exists():
            shutil.copy2(HERE / name, target)
            target.chmod(0o755)


class Run:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.cfg = read(self.root / 'config.json')
        self.authors = authors_of(self.cfg)
        self.engine = ENGINES[self.cfg['engine']](self.cfg, self.root) if self.cfg['engine'] in ENGINES else None
        self.state = read(self.root / 'state.json', {'status': 'new', 'stages': {}, 'authors': {}, 'selector': {}})
        snapshot_templates(self.root)

    # paths
    def adir(self, author):
        return self.root / 'authors' / author

    def work(self, author):
        return self.adir(author) / 'work'

    def save_state(self, **updates):
        self.state.update(updates, updated=now())
        save(self.root / 'state.json', self.state)

    # one phase of one agent, with up to three attempts in the same session
    def turn(self, who, phase, prompt, output, validator, cwd, env, session, resume, spec):
        root = (self.root / 'selector' if who == 'selector' else self.adir(who)) / phase
        accepted = root / 'accepted.json'
        if accepted.exists():
            receipt = read(accepted)
            if sha(output) != receipt['output_sha256']:
                raise ValueError(f'{who} {phase}: accepted output changed on disk')
            return receipt
        history = sorted(root.glob('attempt-*/result.json'))
        if history and not session:
            session = read(history[-1]).get('session')
            resume = bool(session)
        error = ''
        timeout = int(self.cfg['turn_timeout_hours'] * 3600)
        start = len(history) + 1
        for number in range(start, start + MAX_ATTEMPTS):
            attempt = root / f'attempt-{number:02d}'
            attempt.mkdir(parents=True, exist_ok=True)
            text = prompt if not error else f'{FIX_PREFIX}{error}\nOriginal task:\n{prompt}'
            (attempt / 'prompt.md').write_text(text, encoding='utf-8')
            if not session:
                session = self.engine.new_session()
            result = self.engine.run(text, cwd, session, resume, env, self.root / 'logs' / f'{who}-{phase}.log',
                                     timeout, spec)
            save(attempt / 'result.json', dict(result, at=now()))
            if not result.get('ok') or not result.get('session'):
                raise ValueError(f'{who} {phase}: agent turn failed: {result.get("error")}')
            if session and result['session'] != session and resume:
                raise ValueError(f'{who} {phase}: the agent session changed ({session} -> {result["session"]})')
            session, resume = result['session'], True
            try:
                validator()
            except (ValueError, KeyError, TypeError, OSError) as exc:
                error = f'{type(exc).__name__}: {exc}'
                save(attempt / 'validation.json', {'ok': False, 'error': error})
                if number == start + MAX_ATTEMPTS - 1:
                    raise ValueError(f'{who} {phase}: output still invalid after {MAX_ATTEMPTS} attempts: {error}')
                continue
            receipt = {'ok': True, 'phase': phase, 'who': who, 'session': session, 'at': now(),
                       'output': str(output), 'output_sha256': sha(output)}
            save(accepted, receipt)
            return receipt

    # ---- stages
    def generate_author(self, author):
        work = self.work(author)
        prepare_workspace(work)
        out = work / 'out' / 'IDEAS.json'
        cfg = self.cfg
        spec = {'phase': 'generate', 'author': author, 'output': str(out), 'cards': cfg['cards']}
        receipt = self.turn(author, 'generate', render(cfg, 'generate', work, root=self.root), out,
                            lambda: validate_generation(work / 'out', cfg['cards']), work,
                            {'INSIGHTPRO_READING_OUT': str(work / 'out')}, None, False, spec)
        save(self.adir(author) / 'session.json', {'engine': cfg['engine'], 'session': receipt['session']})
        return receipt

    def freeze_generation(self):
        pool = []
        for ai, author in enumerate(self.authors):
            out = self.work(author) / 'out'
            cards = validate_generation(out, self.cfg['cards'])
            for name in ('IDEAS.json', 'IDEA.md', 'SEARCH_LOG.md'):
                make_readonly(out / name)
            for i, idea in enumerate(cards, 1):
                pool.append({'card_id': f'c-{ai * self.cfg["cards"] + i:03d}', 'author': author, 'idea': idea})
        freeze(self.root / 'generation.json', pool)
        for author in self.authors:
            freeze(self.work(author) / 'debate' / 'generation.json', pool)
            (self.work(author) / 'out' / 'debate' / 'lookups').mkdir(parents=True, exist_ok=True)
        return pool

    def followup_author(self, author, phase):
        pool = read(self.root / 'generation.json')
        own = [c['card_id'] for c in pool if c['author'] == author]
        session = read(self.adir(author) / 'session.json')['session']
        work = self.work(author)
        name = 'DISCUSSION.json' if phase == 'discuss' else 'FINAL.json'
        out = work / 'out' / 'debate' / name
        if phase == 'discuss':
            check = lambda: validate_discussion(read(out), author, pool, self.authors)
        else:
            check = lambda: validate_response(read(out), author, pool, self.authors)
        spec = {'phase': phase, 'author': author, 'output': str(out), 'pool': pool, 'authors': self.authors}
        receipt = self.turn(author, phase, render(self.cfg, phase, work, author, own, root=self.root), out, check, work,
                            {'INSIGHTPRO_READING_OUT': str(work / 'out' / 'debate' / 'lookups')}, session, True, spec)
        if receipt['session'] != session:
            raise ValueError(f'{author} {phase}: did not continue the generation session')
        make_readonly(out)
        return receipt

    def collect(self, phase):
        pool = read(self.root / 'generation.json')
        rows = []
        for author in self.authors:
            out = self.work(author) / 'out' / 'debate' / ('DISCUSSION.json' if phase == 'discuss' else 'FINAL.json')
            data = read(out)
            (validate_discussion if phase == 'discuss' else validate_response)(data, author, pool, self.authors)
            rows.append(merge_peer_notes(data) if phase == 'discuss' else data)
        if phase == 'discuss':
            freeze(self.root / 'discussions.json', rows)
            for author in self.authors:
                freeze(self.work(author) / 'debate' / 'discussions.json', rows)
            return rows
        final = [dict(d['idea'], id=d['card_id'], author=r['author'])
                 for r in rows for d in r['decisions'] if d['action'] != 'withdraw']
        top = self.cfg.get('top', 5)
        if len(final) < top:
            raise ValueError(f'only {len(final)} active cards remain after the responses; at least {top} are needed '
                             f'for a Top{top} (no automatic filling)')
        freeze(self.root / 'responses.json', rows)
        freeze(self.root / 'final_pool.json', final)
        return final

    def select(self):
        work = self.root / 'selector' / 'work'
        prepare_workspace(work)
        final = read(self.root / 'final_pool.json')
        for name in ('final_pool.json', 'discussions.json', 'responses.json'):
            freeze(work / 'debate' / name, read(self.root / name))
        out = work / 'out' / 'TOP5.json'
        ids = [c['id'] for c in final]
        top = self.cfg.get('top', 5)
        spec = {'phase': 'select', 'output': str(out), 'active_ids': ids, 'top': top}
        receipt = self.turn('selector', 'select', render(self.cfg, 'select', work, root=self.root), out,
                            lambda: validate_selection(read(out), ids, top), work,
                            {'INSIGHTPRO_READING_OUT': str(work / 'out' / 'lookups')}, None, False, spec)
        author_sessions = {read(self.adir(a) / 'session.json')['session'] for a in self.authors}
        if receipt['session'] in author_sessions:
            raise ValueError('the selector reused an author session')
        return receipt

    def export(self):
        final = {c['id']: c for c in read(self.root / 'final_pool.json')}
        top5 = read(self.root / 'selector' / 'work' / 'out' / 'TOP5.json')['top5']
        freeze(self.root / 'TOP5.json', {'top5': top5})
        freeze(self.root / 'IDEAS.json', [dict(final[r['card']], rank=r['rank'], selector_reason=r['reason'])
                                          for r in top5])
        pool = read(self.root / 'generation.json')
        responses = read(self.root / 'responses.json')
        actions = [d['action'] for r in responses for d in r['decisions']]
        lines = [f'# InsightPro Multi run (web version)', '',
                 f'- Question: {self.cfg["question"]}',
                 f'- Domain: {self.cfg["domain_name"]} (`{self.cfg["domain"]}`)',
                 f'- Engine: {self.cfg["engine"]}; {self.cfg["authors"]} authors x {self.cfg["cards"]} cards; '
                 f'started {self.cfg["created"]}, finished {now()}',
                 f'- Cards: {len(pool)} generated; {actions.count("revise")} revised, {actions.count("retain")} retained, '
                 f'{actions.count("withdraw")} withdrawn; {len(final)} active',
                 f'- Spend: {usage_line(self.root)}',
                 '', f'## Selector Top{len(top5)}', '']
        for r in top5:
            card = final[r['card']]
            lines += [f'{r["rank"]}. **{card.get("title")}** (`{r["card"]}`, {card.get("author")})',
                      f'   - {r["reason"]}']
        lines += ['', f'Files: `IDEAS.json` (Top{len(top5)} cards in rank order), `TOP5.json`, `generation.json`, '
                  '`discussions.json`, `responses.json`, `final_pool.json`; each author\'s IDEA.md and SEARCH_LOG.md '
                  'are under `authors/<author>/work/out/`.']
        (self.root / 'SUMMARY.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')

    def export_pool(self, title):
        pool = read(self.root / 'generation.json')
        freeze(self.root / 'IDEAS.json', [dict(c['idea'], id=c['card_id'], author=c['author']) for c in pool])
        lines = [f'# {title}', '', f'- Question: {self.cfg["question"]}',
                 f'- Domain: {self.cfg["domain_name"]} (`{self.cfg["domain"]}`)',
                 f'- {self.cfg["authors"]} independent authors x {self.cfg["cards"]} ideas = {len(pool)} ideas '
                 f'(no discussion or selection); finished {now()}', f'- Spend: {usage_line(self.root)}', '',
                 '## Ideas', '']
        for c in pool:
            lines.append(f'- **{c["idea"].get("title")}** (`{c["card_id"]}`, {c["author"]})')
        lines += ['', 'Files: `IDEAS.json` (all ideas, with card id and author), `generation.json`; each author\'s '
                  'IDEA.md and SEARCH_LOG.md are under `authors/<author>/work/out/`.']
        (self.root / 'SUMMARY.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')

    # ---- driver
    def parallel(self, fn, phase):
        failures = {}
        with ThreadPoolExecutor(max_workers=self.cfg['parallel']) as pool:
            futures = {a: pool.submit(fn, a) for a in self.authors}
            for author, fut in futures.items():
                try:
                    fut.result()
                    self.state['authors'].setdefault(author, {})[phase] = 'completed'
                except Exception as exc:  # keep the other authors' work; report all failures
                    failures[author] = f'{type(exc).__name__}: {exc}'
                    self.state['authors'].setdefault(author, {})[phase] = 'failed'
        self.save_state()
        if failures:
            raise ValueError(f'{phase} incomplete for {len(failures)} author(s): ' +
                             '; '.join(f'{a}: {e}' for a, e in failures.items()))

    def drive(self):
        self.save_state(status='running', pid=os.getpid(), started=self.state.get('started') or now(), error=None)
        try:
            stages = self.state['stages']
            if stages.get('generate') != 'completed':
                self.save_state(phase='generate'); log(self.root, 'generate: starting authors')
                self.parallel(self.generate_author, 'generate')
                self.freeze_generation(); stages['generate'] = 'completed'; self.save_state()
            if self.cfg.get('mode') == 'parallel':
                self.export_pool('InsightPro parallel run (web version)')
                self.save_state(status='completed', phase='done', finished=now())
                log(self.root, f'completed: {self.root / "SUMMARY.md"}')
                return
            for phase in ('discuss', 'respond'):
                if stages.get(phase) != 'completed':
                    self.save_state(phase=phase); log(self.root, f'{phase}: resuming author sessions')
                    self.parallel(lambda a, p=phase: self.followup_author(a, p), phase)
                    self.collect(phase); stages[phase] = 'completed'; self.save_state()
            if stages.get('select') != 'completed':
                self.save_state(phase='select'); log(self.root, 'select: fresh selector session')
                self.select(); stages['select'] = 'completed'; self.save_state()
            self.export()
            self.save_state(status='completed', phase='done', finished=now())
            log(self.root, f'completed: {self.root / "SUMMARY.md"}')
        except Exception as exc:
            self.save_state(status='needs_attention', error=f'{type(exc).__name__}: {exc}')
            log(self.root, f'stopped: {type(exc).__name__}: {exc}')
            raise


# ---------------------------------------------------------------- CLI

def fetch_domain(domain):
    req = Request(f'{API}/api/v1/domains/{quote(domain, safe="")}?lang=en',
                  headers={'User-Agent': 'insightpro-plugin/0.2', 'Accept': 'application/json'})
    with urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode('utf-8'))['data']
    return data.get('name_en') or data.get('name') or domain


def locked(root):
    fh = open(Path(root) / '.lock', 'w')
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit(f'another orchestrator is already running on {root}')
    return fh


def detach(args_list, root):
    logf = open(Path(root) / 'logs' / 'orchestrator.out', 'a')
    proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), *args_list], stdin=subprocess.DEVNULL,
                            stdout=logf, stderr=subprocess.STDOUT, start_new_session=True, cwd=str(root))
    print(json.dumps({'run_dir': str(root), 'pid': proc.pid, 'status': f'python3 {__file__} status --run-dir {root}'}))


def pairs(items, flag):
    out = {}
    for item in items:
        key, sep, value = item.partition('=')
        if not sep or not key:
            raise SystemExit(f'--{flag} expects KEY=VALUE, got {item!r}')
        out[key] = value
    if flag == 'secret-env':
        for key, path in out.items():
            if not Path(path).expanduser().is_file():
                raise SystemExit(f'--secret-env {key}: file not found: {path}')
    return out


def check_counts(mode, authors, cards, top=None):
    if authors < 1 or cards < 1:
        raise SystemExit('--authors and --cards must be at least 1')
    if mode == 'multi':
        if authors < 2:
            raise SystemExit('multi mode needs at least 2 authors (they discuss each other\'s cards); '
                             'use --mode parallel for a single author')
        if top < 1 or authors * cards < top:
            raise SystemExit(f'--top {top} needs at least {top} cards in total (authors x cards >= top)')


def default_root(question, mode):
    return Path.cwd() / 'insightpro_runs' / f'{datetime.now().strftime("%Y-%m-%d")}-{mode}-{slug(question)}'


def cmd_start(a):
    engine = a.engine or detect_engine()
    root = Path(a.run_dir or default_root(a.question, a.mode)).resolve()
    if (root / 'config.json').exists():
        raise SystemExit(f'{root} already has a run; use: resume --run-dir {root}')
    check_counts(a.mode, a.authors, a.cards, a.top)
    if engine != 'fake' and not shutil.which(a.bin or engine):
        raise SystemExit(f'cannot find the "{a.bin or engine}" command; install and log in to it, or pass --bin')
    try:
        domain_name = a.domain_name or fetch_domain(a.domain)
    except Exception as exc:
        raise SystemExit(f'cannot look up domain "{a.domain}" in InsightPro ({exc}); find ids with insightpro.py domains')
    (root / 'logs').mkdir(parents=True, exist_ok=True)
    cfg = {'question': a.question, 'domain': a.domain, 'domain_name': domain_name, 'engine': engine,
           'mode': a.mode, 'top': a.top if a.mode == 'multi' else None,
           'authors': a.authors, 'cards': a.cards, 'parallel': a.parallel or a.authors,
           'turn_timeout_hours': a.turn_timeout_hours, 'date': datetime.now().strftime('%Y-%m-%d'),
           'created': now(), 'api': API, 'protocol': 'InsightPro multi-api, web version (plugin)',
           'engine_options': {'bin': a.bin, 'model': a.model, 'effort': a.effort, 'max_budget_usd': a.max_budget_usd,
                              'permission_mode': a.permission_mode, 'env': pairs(a.env, 'env'),
                              'secret_env': pairs(a.secret_env, 'secret-env'),
                              'isolate_config': a.isolate_claude_config}}
    save(root / 'config.json', cfg)
    print(f'run folder: {root}', flush=True)
    if a.detach:
        return detach(['resume', '--run-dir', str(root)], root)
    with locked(root):
        Run(root).drive()


def cmd_resume(a):
    root = Path(a.run_dir).resolve()
    if read(root / 'config.json').get('mode') == 'team':
        raise SystemExit('team runs are driven by the calling agent\'s subagents; check them with team-collect')
    if a.detach:
        (root / 'logs').mkdir(exist_ok=True)
        return detach(['resume', '--run-dir', str(root)], root)
    with locked(root):
        Run(root).drive()


def cmd_status(a):
    root = Path(a.run_dir).resolve()
    cfg, st = read(root / 'config.json'), read(root / 'state.json', {})
    alive = False
    if st.get('pid'):
        try:
            os.kill(st['pid'], 0); alive = st.get('status') == 'running'
        except OSError:
            alive = False
    print(f'run: {root}\nquestion: {cfg["question"]}\ndomain: {cfg["domain_name"]} ({cfg["domain"]})\n'
          f'mode: {cfg.get("mode", "multi")}' + (f' (Top{cfg.get("top") or 5})' if cfg.get('mode', 'multi') == 'multi' else '') +
          f'; engine: {cfg["engine"]}; {cfg["authors"]} authors x {cfg["cards"]} cards')
    print(f'status: {st.get("status", "new")}{" (process alive)" if alive else ""}; phase: {st.get("phase", "-")}; '
          f'updated: {st.get("updated", "-")}')
    print(f'spend so far: {usage_line(root)}')
    if st.get('error'):
        print(f'error: {st["error"]}')
    for phase in (PHASES if cfg.get('mode', 'multi') == 'multi' else ['generate']):
        print(f'  {phase:9s} {st.get("stages", {}).get(phase, "pending")}')
    for author, phases in sorted(st.get('authors', {}).items()):
        print(f'  {author}: ' + ', '.join(f'{p}={s}' for p, s in phases.items()))
    if (root / 'SUMMARY.md').exists():
        print(f'summary: {root / "SUMMARY.md"}')
    if st.get('status') == 'needs_attention':
        print(f'fix the cause above, then: python3 {Path(__file__).resolve()} resume --run-dir {root} --detach')


TEAM_HEADER = """# Task for {author} (InsightPro team run)

Your working folder is: {work}
Run every shell command from that folder (start each command with `cd {work} && `), so that tools/ and out/
below resolve inside it, and create every file under {work}/out/. Do not read or modify the other authors'
folders under {authors_dir}. Do not start subagents.
When you have finished and checked the deliverables, reply with the titles of your ideas and the path of
{work}/out/IDEAS.json.

---

"""


def cmd_team_prepare(a):
    check_counts('team', a.authors, a.cards)
    root = Path(a.run_dir or default_root(a.question, 'team')).resolve()
    if (root / 'config.json').exists():
        raise SystemExit(f'{root} already has a run; use: team-collect --run-dir {root}')
    try:
        domain_name = a.domain_name or fetch_domain(a.domain)
    except Exception as exc:
        raise SystemExit(f'cannot look up domain "{a.domain}" in InsightPro ({exc}); find ids with insightpro.py domains')
    (root / 'logs').mkdir(parents=True, exist_ok=True)
    cfg = {'question': a.question, 'domain': a.domain, 'domain_name': domain_name, 'engine': 'subagents',
           'mode': 'team', 'top': None, 'authors': a.authors, 'cards': a.cards, 'parallel': a.authors,
           'turn_timeout_hours': 0, 'date': datetime.now().strftime('%Y-%m-%d'), 'created': now(), 'api': API,
           'protocol': 'InsightPro web protocol, N independent authors as subagents (plugin)', 'engine_options': {}}
    save(root / 'config.json', cfg)
    run = Run(root)
    out = []
    for author in run.authors:
        work = run.work(author)
        prepare_workspace(work)
        task = run.adir(author) / 'TASK.md'
        task.write_text(TEAM_HEADER.format(author=author, work=work, authors_dir=root / 'authors') +
                        render(cfg, 'generate', work, root=root), encoding='utf-8')
        out.append({'author': author, 'task_file': str(task), 'work_dir': str(work)})
    run.save_state(status='prepared', phase='generate')
    print(json.dumps({'run_dir': str(root), 'authors': out,
                      'message_for_each_author': 'Read your task file {task_file} completely, then carry it out.'},
                     ensure_ascii=False, indent=1))


def cmd_team_collect(a):
    run = Run(a.run_dir)
    problems = {}
    for author in run.authors:
        try:
            validate_generation(run.work(author) / 'out', run.cfg['cards'])
        except ValueError as exc:
            problems[author] = str(exc)
    if problems:
        run.save_state(status='needs_attention', error=f'{len(problems)} author(s) incomplete')
        print(json.dumps({'ok': False, 'problems': problems,
                          'next': 'send each problem back to that author (or a new author agent on the same folder), '
                                  'then run team-collect again'}, ensure_ascii=False, indent=1))
        return 1
    run.freeze_generation()
    run.export_pool('InsightPro team run (web version)')
    run.state['stages']['generate'] = 'completed'
    run.save_state(status='completed', phase='done', finished=now(), error=None)
    print(json.dumps({'ok': True, 'ideas': str(run.root / 'IDEAS.json'), 'summary': str(run.root / 'SUMMARY.md'),
                      'count': len(read(run.root / 'generation.json'))}, ensure_ascii=False, indent=1))
    return 0


def cmd_prompt(a):
    run = Run(a.run_dir)
    if a.phase == 'select':
        print(render(run.cfg, 'select', run.root / 'selector' / 'work', root=run.root))
        return
    author = a.author or run.authors[0]
    own = [f'c-{(run.authors.index(author)) * run.cfg["cards"] + i:03d}' for i in range(1, run.cfg['cards'] + 1)]
    print(render(run.cfg, a.phase, run.work(author), author, own, root=run.root))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest='cmd', required=True)
    s = sub.add_parser('start', help='create a run folder and run all stages')
    s.add_argument('--question', required=True)
    s.add_argument('--domain', required=True, help='InsightPro domain id (find one with insightpro.py domains)')
    s.add_argument('--domain-name', help='skip the API lookup of the domain name')
    s.add_argument('--engine', choices=sorted(ENGINES), help='default: the agent this runs in, else claude, else codex')
    s.add_argument('--mode', choices=['multi', 'parallel'], default='multi',
                   help='multi: generate, discuss, respond, select (default); parallel: generate only, keep all cards')
    s.add_argument('--authors', type=int, default=6); s.add_argument('--cards', type=int, default=5)
    s.add_argument('--top', type=int, default=5, help='multi mode: how many cards the selector ranks (default 5)')
    s.add_argument('--parallel', type=int, help='concurrent author sessions (default: all authors)')
    s.add_argument('--model'); s.add_argument('--effort', help='reasoning effort passed to the engine')
    s.add_argument('--max-budget-usd', type=float, help='Claude only: budget per agent turn')
    s.add_argument('--permission-mode', help='Claude only (default acceptEdits; tools are pre-approved)')
    s.add_argument('--bin', help='path of the claude / codex executable')
    s.add_argument('--env', action='append', default=[], metavar='KEY=VALUE',
                   help='extra environment for agent processes (e.g. ANTHROPIC_BASE_URL=...); repeatable')
    s.add_argument('--secret-env', action='append', default=[], metavar='KEY=FILE',
                   help='set KEY from the contents of FILE at run time (only the path is stored); repeatable')
    s.add_argument('--isolate-claude-config', action='store_true',
                   help='Claude only: give agent sessions their own config dir (no user hooks/plugins; '
                        'needs credentials through --env/--secret-env)')
    s.add_argument('--turn-timeout-hours', type=float, default=4.0)
    s.add_argument('--run-dir', help='default: ./insightpro_runs/<date>-multi-<slug>')
    s.add_argument('--detach', action='store_true', help='run in the background and return immediately')
    s.set_defaults(func=cmd_start)
    s = sub.add_parser('team-prepare', help='lay out folders and task files for subagent authors (no engine)')
    s.add_argument('--question', required=True); s.add_argument('--domain', required=True)
    s.add_argument('--domain-name'); s.add_argument('--authors', type=int, default=3)
    s.add_argument('--cards', type=int, default=2); s.add_argument('--run-dir')
    s.set_defaults(func=cmd_team_prepare)
    s = sub.add_parser('team-collect', help='validate subagent outputs and merge all ideas')
    s.add_argument('--run-dir', required=True); s.set_defaults(func=cmd_team_collect)
    s = sub.add_parser('resume', help='continue an interrupted run'); s.add_argument('--run-dir', required=True)
    s.add_argument('--detach', action='store_true'); s.set_defaults(func=cmd_resume)
    s = sub.add_parser('status', help='show progress'); s.add_argument('--run-dir', required=True)
    s.set_defaults(func=cmd_status)
    s = sub.add_parser('prompt', help='print the prompt a stage would send')
    s.add_argument('--run-dir', required=True); s.add_argument('--phase', choices=PHASES, required=True)
    s.add_argument('--author'); s.set_defaults(func=cmd_prompt)
    a = p.parse_args(argv)
    try:
        return a.func(a) or 0
    except ValueError as exc:
        print(f'multi.py: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
