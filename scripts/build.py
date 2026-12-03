#!/usr/bin/env python3
"""Deterministic cross-harness plugin builder & sync tool for InsightPro.

Keeps harness-specific files directly in `plugins/<harness>/` (single source of
truth for each adapter) while syncing shared `core/` + `core/skills/insightpro/adapters/`
into each plugin package and verifying `marketplace.json` + checksums.

Usage:
  python3 scripts/build.py [--check]
"""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent.parent
CORE = ROOT / 'core'
PLUGINS = ROOT / 'plugins'

if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))

from insightpro_core import CORE_VERSION, SCHEMA_VERSION  # noqa: E402

TARGETS = {
    'agy': PLUGINS / 'agy' / 'insightpro',
    'codex': PLUGINS / 'codex' / 'insightpro',
    'claude-code': PLUGINS / 'claude-code' / 'insightpro',
    'dsh': PLUGINS / 'dsh' / 'dsh-plugin-insightpro',
}

IGNORE_PATTERNS = shutil.ignore_patterns('__pycache__', '*.pyc', '*.pyo', '.DS_Store')


def load_core_metadata():
    return json.loads((CORE / 'metadata.json').read_text(encoding='utf-8'))


def git_provenance():
    head = 'unknown'
    dirty = True
    try:
        out = subprocess.check_output(
            ['git', '-C', str(ROOT), 'rev-parse', '--short', 'HEAD'],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        if out:
            head = out
        st = subprocess.check_output(
            ['git', '-C', str(ROOT), 'status', '--porcelain'],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        dirty = bool(st)
    except Exception:
        pass
    return head, dirty


def _is_generated_target_rel(harness, rel_posix):
    if rel_posix == 'skills/insightpro' or rel_posix.startswith('skills/insightpro/'):
        return True
    if rel_posix == 'LICENSE':
        return True
    if harness == 'dsh' and rel_posix == 'README.md':
        return True
    return False


def compute_source_tree_sha256(harness, dst_dir):
    """Compute a deterministic digest across `core/`, adapter files in `dst_dir`, `scripts/build.py`, and root docs."""
    entries = []
    for p in sorted(CORE.rglob('*')):
        if p.is_file() and '__pycache__' not in p.parts and p.suffix not in ('.pyc', '.pyo') and p.name != '.DS_Store':
            entries.append((f'core/{p.relative_to(CORE).as_posix()}', p.read_bytes()))

    for p in sorted(dst_dir.rglob('*')):
        if not p.is_file() or '__pycache__' in p.parts or p.suffix in ('.pyc', '.pyo') or p.name == '.DS_Store':
            continue
        rel = p.relative_to(dst_dir).as_posix()
        if not _is_generated_target_rel(harness, rel):
            entries.append((f'adapter/{rel}', p.read_bytes()))

    for root_file in (ROOT / 'scripts' / 'build.py', ROOT / 'LICENSE', ROOT / 'README.md'):
        if root_file.is_file():
            entries.append((root_file.relative_to(ROOT).as_posix(), root_file.read_bytes()))

    h = hashlib.sha256()
    for name, raw in sorted(entries, key=lambda item: item[0]):
        h.update(name.encode('utf-8'))
        h.update(b'\0')
        h.update(raw)
        h.update(b'\0')
    return h.hexdigest()


def split_frontmatter(raw):
    if not raw.startswith('---\n'):
        raise ValueError('SKILL.md must start with YAML frontmatter "---\\n"')
    end = raw.find('\n---\n', 4)
    if end == -1:
        raise ValueError('Unterminated YAML frontmatter in SKILL.md')
    return raw[4:end], raw[end + 5:]


def format_frontmatter_scalar(key, value):
    if '\n' in value:
        indented = '\n'.join(f'  {line}' for line in value.splitlines())
        return f'{key}: |-\n{indented}'
    return f'{key}: {value}'


def compose_skill_markdown(core_skill_text, harness):
    fm_block, body = split_frontmatter(core_skill_text)
    adapters_dir = CORE / 'skills' / 'insightpro' / 'adapters'
    extra_fm = adapters_dir / f'{harness}_frontmatter.json'
    if extra_fm.is_file():
        additions = json.loads(extra_fm.read_text(encoding='utf-8'))
        extra_lines = [format_frontmatter_scalar(k, str(v)) for k, v in additions.items()]
        fm_block = fm_block + '\n' + '\n'.join(extra_lines)

    adapter_md = adapters_dir / f'{harness}.md'
    adapter_text = adapter_md.read_text(encoding='utf-8').strip() if adapter_md.is_file() else ''
    composed = f'---\n{fm_block}\n---\n{body.rstrip()}\n'
    if adapter_text:
        composed += f'\n{adapter_text}\n'
    return composed


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def stamp_manifest(path, meta, *, extra_updates=None):
    data = json.loads(path.read_text(encoding='utf-8'))
    if 'version' in data:
        data['version'] = CORE_VERSION
    for key in ('description', 'homepage', 'license', 'keywords'):
        if key in data and key in meta:
            data[key] = meta[key]
    if 'author' in data and isinstance(data['author'], dict):
        data['author'] = dict(meta['author'])
    if 'repository' in data:
        if isinstance(data['repository'], dict):
            data['repository'] = {'type': 'git', 'url': f'git+{meta["repository"]}.git'}
        else:
            data['repository'] = meta['repository']
    if extra_updates:
        extra_updates(data)
    write_json(path, data)


def sync_core_skill_and_scripts(skill_dst, harness, meta):
    if skill_dst.exists():
        shutil.rmtree(skill_dst)
    skill_dst.mkdir(parents=True, exist_ok=True)

    refs_src = CORE / 'skills' / 'insightpro' / 'references'
    refs_dst = skill_dst / 'references'
    refs_dst.mkdir(parents=True, exist_ok=True)
    for ref in sorted(refs_src.glob('*.md')):
        shutil.copy2(ref, refs_dst / ref.name)

    core_skill_md = (CORE / 'skills' / 'insightpro' / 'SKILL.md').read_text(encoding='utf-8')
    (skill_dst / 'SKILL.md').write_text(compose_skill_markdown(core_skill_md, harness), encoding='utf-8')

    scripts_dst = skill_dst / 'scripts'
    scripts_dst.mkdir(parents=True, exist_ok=True)
    shutil.copytree(CORE / 'insightpro_core', scripts_dst / 'insightpro_core', ignore=IGNORE_PATTERNS)
    shutil.copytree(CORE / 'schemas', scripts_dst / 'schemas', ignore=IGNORE_PATTERNS)
    shutil.copy2(CORE / 'VERSION', scripts_dst / 'VERSION')
    shutil.copy2(CORE / 'metadata.json', scripts_dst / 'metadata.json')
    cli_dst = scripts_dst / 'insightpro_cli.py'
    shutil.copy2(CORE / 'insightpro_cli.py', cli_dst)
    cli_dst.chmod(0o755)

    res_dir = skill_dst / 'resources'
    res_dir.mkdir(parents=True, exist_ok=True)
    write_json(
        res_dir / 'skill_metadata.json',
        {
            'name': meta['name'],
            'description': meta['description'],
            'core_version': CORE_VERSION,
            'schema_version': SCHEMA_VERSION,
        },
    )


def sync_target(harness, dst_dir, head, dirty, meta):
    if not dst_dir.is_dir():
        raise FileNotFoundError(f'Missing plugin adapter directory for {harness}: {dst_dir}')

    if harness == 'agy':
        stamp_manifest(
            dst_dir / 'plugin.json',
            meta,
            extra_updates=lambda d: d.update(
                {'displayName': meta['displayName'], 'suggestedPrompts': meta['suggestedPrompts']}
            ),
        )
        for py in (dst_dir / 'hooks').glob('*.py'):
            py.chmod(0o755)

    elif harness == 'codex':
        def _upd_codex(d):
            if isinstance(d.get('interface'), dict):
                d['interface']['displayName'] = meta['displayName']
                d['interface']['shortDescription'] = meta['shortDescription']
                d['interface']['longDescription'] = meta['longDescription']
                d['interface']['developerName'] = meta['author']['name']
                d['interface']['websiteURL'] = meta['homepage']
                d['interface']['defaultPrompt'] = meta['suggestedPrompts']

        stamp_manifest(dst_dir / '.codex-plugin' / 'plugin.json', meta, extra_updates=_upd_codex)

    elif harness == 'claude-code':
        stamp_manifest(dst_dir / '.claude-plugin' / 'plugin.json', meta)
        for py in (dst_dir / 'hooks').glob('*.py'):
            py.chmod(0o755)

    elif harness == 'dsh':
        stamp_manifest(
            dst_dir / 'package.json',
            meta,
            extra_updates=lambda d: d.update({'description': f'DeepSeek Harness (DSH) bundle: {meta["shortDescription"]}'}),
        )
        readme = ROOT / 'README.md'
        if readme.is_file():
            shutil.copy2(readme, dst_dir / 'README.md')
        else:
            (dst_dir / 'README.md').write_text('# dsh-plugin-insightpro\n', encoding='utf-8')

    else:
        raise ValueError(f'Unknown harness: {harness}')

    if (ROOT / 'LICENSE').is_file():
        shutil.copy2(ROOT / 'LICENSE', dst_dir / 'LICENSE')

    skill_dst = dst_dir / 'skills' / 'insightpro'
    sync_core_skill_and_scripts(skill_dst, harness, meta)

    file_hashes = {}
    for p in sorted(dst_dir.rglob('*')):
        if not p.is_file() or '__pycache__' in p.parts or p.suffix in ('.pyc', '.pyo') or p.name == '.DS_Store':
            continue
        rel = p.relative_to(dst_dir).as_posix()
        if rel.endswith('build_manifest.json'):
            continue
        file_hashes[rel] = hashlib.sha256(p.read_bytes()).hexdigest()

    manifest = {
        'core_version': CORE_VERSION,
        'schema_version': SCHEMA_VERSION,
        'adapter': harness,
        'adapter_version': CORE_VERSION,
        'source_tree_sha256': compute_source_tree_sha256(harness, dst_dir),
        'git_head': head,
        'git_dirty': dirty,
        'files': file_hashes,
    }
    write_json(skill_dst / 'resources' / 'build_manifest.json', manifest)


def sync_marketplaces(root_dir=ROOT, meta=None):
    meta = meta or load_core_metadata()
    claude_mp = root_dir / '.claude-plugin' / 'marketplace.json'
    write_json(
        claude_mp,
        {
            'name': meta['name'],
            'owner': {'name': meta['author']['name']},
            'metadata': {
                'description': meta['shortDescription'],
                'version': CORE_VERSION,
            },
            'plugins': [
                {
                    'name': meta['name'],
                    'source': './plugins/claude-code/insightpro',
                    'version': CORE_VERSION,
                    'description': meta['shortDescription'],
                }
            ],
        },
    )

    codex_mp = root_dir / '.agents' / 'plugins' / 'marketplace.json'
    write_json(
        codex_mp,
        {
            'name': meta['name'],
            'interface': {'displayName': meta['displayName']},
            'plugins': [
                {
                    'name': meta['name'],
                    'source': {'source': 'local', 'path': './plugins/codex/insightpro'},
                    'policy': {'installation': 'AVAILABLE', 'authentication': 'ON_INSTALL'},
                    'category': 'Productivity',
                }
            ],
        },
    )


def build_all(plugins_root=PLUGINS, root_dir=ROOT):
    head, dirty = git_provenance()
    meta = load_core_metadata()
    for harness, target in TARGETS.items():
        rel = target.relative_to(PLUGINS)
        sync_target(harness, plugins_root / rel, head, dirty, meta)
    sync_marketplaces(root_dir, meta)


def _snapshot_tree(base_dir):
    files = {}
    for p in sorted(base_dir.rglob('*')):
        if not p.is_file():
            continue
        if '__pycache__' in p.parts or p.suffix in ('.pyc', '.pyo') or p.name == '.DS_Store':
            continue
        rel = p.relative_to(base_dir).as_posix()
        if rel.endswith('build_manifest.json'):
            data = json.loads(p.read_text(encoding='utf-8'))
            data.pop('git_head', None)
            data.pop('git_dirty', None)
            files[rel] = json.dumps(data, sort_keys=True).encode('utf-8')
        else:
            files[rel] = p.read_bytes()
    return files


def check_all():
    head, dirty = git_provenance()
    meta = load_core_metadata()
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        tmp_plugins = tmp_path / 'plugins'
        (tmp_path / '.claude-plugin').mkdir()
        (tmp_path / '.agents' / 'plugins').mkdir(parents=True)

        # Copy only hand-written adapter files into temp targets, then sync Core fresh
        for harness, live_dir in TARGETS.items():
            tmp_dst = tmp_plugins / live_dir.relative_to(PLUGINS)
            tmp_dst.mkdir(parents=True, exist_ok=True)
            for p in sorted(live_dir.rglob('*')):
                if not p.is_file() or '__pycache__' in p.parts or p.suffix in ('.pyc', '.pyo') or p.name == '.DS_Store':
                    continue
                rel = p.relative_to(live_dir).as_posix()
                if not _is_generated_target_rel(harness, rel):
                    out_p = tmp_dst / rel
                    out_p.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(p, out_p)
            sync_target(harness, tmp_dst, head, dirty, meta)

        sync_marketplaces(tmp_path, meta)

        mismatches = []
        for harness, live_dir in TARGETS.items():
            if not live_dir.is_dir():
                mismatches.append(f'Missing package directory: {live_dir}')
                continue
            expected = _snapshot_tree(tmp_plugins / live_dir.relative_to(PLUGINS))
            actual = _snapshot_tree(live_dir)
            if set(expected) != set(actual):
                only_exp = sorted(set(expected) - set(actual))
                only_act = sorted(set(actual) - set(expected))
                mismatches.append(f'{harness} file set differs: missing={only_exp}, extra={only_act}')
                continue
            for rel, content in expected.items():
                if actual[rel] != content:
                    mismatches.append(f'{harness}/{rel} differs from generated output')

        for mp_rel in ('.claude-plugin/marketplace.json', '.agents/plugins/marketplace.json'):
            live_mp = ROOT / mp_rel
            gen_mp = tmp_path / mp_rel
            if not live_mp.is_file() or live_mp.read_bytes() != gen_mp.read_bytes():
                mismatches.append(f'{mp_rel} is out of date')

        if mismatches:
            print('scripts/build.py --check failed:', file=sys.stderr)
            for m in mismatches:
                print(f'  - {m}', file=sys.stderr)
            return 1
        print('All 4 harness packages and marketplaces match core/ + adapter manifests.')
        return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--check', action='store_true', help='verify plugins and marketplaces match core/ without writing')
    args = ap.parse_args()
    if args.check:
        return check_all()
    build_all()
    print(f'Synced 4 harness packages (v{CORE_VERSION}) in {PLUGINS}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
