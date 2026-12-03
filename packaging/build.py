#!/usr/bin/env python3
"""Deterministic cross-harness plugin packager for InsightPro.

Composes shared `core/` + each thin harness adapter in `integrations/<harness>/`
into ready-to-install packages under `plugins/`, keeping marketplaces in sync.

Usage:
  python3 packaging/build.py [--check]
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
INTEGRATIONS = ROOT / 'integrations'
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


def compute_source_tree_sha256(harness):
    """Compute a deterministic digest across all actual build inputs for `harness`."""
    input_paths = []
    for base in (CORE, INTEGRATIONS / harness):
        for p in sorted(base.rglob('*')):
            if not p.is_file():
                continue
            if '__pycache__' in p.parts or p.suffix in ('.pyc', '.pyo') or p.name == '.DS_Store':
                continue
            input_paths.append(p)
    for root_file in (ROOT / 'packaging' / 'build.py', ROOT / 'LICENSE', ROOT / 'README.md'):
        if root_file.is_file():
            input_paths.append(root_file)

    h = hashlib.sha256()
    for p in sorted(set(input_paths), key=lambda x: str(x.relative_to(ROOT))):
        rel = str(p.relative_to(ROOT))
        h.update(rel.encode('utf-8'))
        h.update(b'\0')
        h.update(p.read_bytes())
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


def compose_skill_markdown(core_skill_text, adapter_dir):
    fm_block, body = split_frontmatter(core_skill_text)
    extra_fm = adapter_dir / 'skill_frontmatter.json'
    if extra_fm.is_file():
        additions = json.loads(extra_fm.read_text(encoding='utf-8'))
        extra_lines = [format_frontmatter_scalar(k, str(v)) for k, v in additions.items()]
        fm_block = fm_block + '\n' + '\n'.join(extra_lines)

    adapter_md = adapter_dir / 'skill_adapter.md'
    adapter_text = adapter_md.read_text(encoding='utf-8').strip() if adapter_md.is_file() else ''
    composed = f'---\n{fm_block}\n---\n{body.rstrip()}\n'
    if adapter_text:
        composed += f'\n{adapter_text}\n'
    return composed


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def stamp_manifest(src, meta, *, extra_updates=None):
    data = json.loads(src.read_text(encoding='utf-8'))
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
    return data


def copy_core_skill_and_scripts(skill_dst, adapter_dir, meta):
    refs_src = CORE / 'skills' / 'insightpro' / 'references'
    refs_dst = skill_dst / 'references'
    refs_dst.mkdir(parents=True, exist_ok=True)
    for ref in sorted(refs_src.glob('*.md')):
        shutil.copy2(ref, refs_dst / ref.name)

    core_skill_md = (CORE / 'skills' / 'insightpro' / 'SKILL.md').read_text(encoding='utf-8')
    (skill_dst / 'SKILL.md').write_text(compose_skill_markdown(core_skill_md, adapter_dir), encoding='utf-8')

    scripts_dst = skill_dst / 'scripts'
    scripts_dst.mkdir(parents=True, exist_ok=True)
    shutil.copytree(CORE / 'insightpro_core', scripts_dst / 'insightpro_core', ignore=IGNORE_PATTERNS)
    shutil.copytree(CORE / 'schemas', scripts_dst / 'schemas', ignore=IGNORE_PATTERNS)
    shutil.copy2(CORE / 'VERSION', scripts_dst / 'VERSION')
    shutil.copy2(CORE / 'metadata.json', scripts_dst / 'metadata.json')
    cli_dst = scripts_dst / 'insightpro_cli.py'
    shutil.copy2(CORE / 'bin' / 'insightpro_cli.py', cli_dst)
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


def build_target(harness, dst_dir, head, dirty, meta):
    adapter_dir = INTEGRATIONS / harness
    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    dst_dir.mkdir(parents=True, exist_ok=True)

    skill_dst = dst_dir / 'skills' / 'insightpro'
    copy_core_skill_and_scripts(skill_dst, adapter_dir, meta)

    if harness == 'agy':
        data = stamp_manifest(
            adapter_dir / 'plugin.json',
            meta,
            extra_updates=lambda d: d.update(
                {'displayName': meta['displayName'], 'suggestedPrompts': meta['suggestedPrompts']}
            ),
        )
        write_json(dst_dir / 'plugin.json', data)
        shutil.copy2(adapter_dir / 'hooks.json', dst_dir / 'hooks.json')
        shutil.copytree(adapter_dir / 'rules', dst_dir / 'rules', ignore=IGNORE_PATTERNS)
        shutil.copytree(adapter_dir / 'hooks', dst_dir / 'hooks', ignore=IGNORE_PATTERNS)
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

        data = stamp_manifest(adapter_dir / 'plugin.json', meta, extra_updates=_upd_codex)
        write_json(dst_dir / '.codex-plugin' / 'plugin.json', data)

    elif harness == 'claude-code':
        data = stamp_manifest(adapter_dir / 'plugin.json', meta)
        write_json(dst_dir / '.claude-plugin' / 'plugin.json', data)
        shutil.copytree(adapter_dir / 'hooks', dst_dir / 'hooks', ignore=IGNORE_PATTERNS)
        for py in (dst_dir / 'hooks').glob('*.py'):
            py.chmod(0o755)

    elif harness == 'dsh':
        pkg_data = stamp_manifest(adapter_dir / 'package.json', meta)
        pkg_data['description'] = f'DeepSeek Harness (DSH) bundle: {meta["shortDescription"]}'
        write_json(dst_dir / 'package.json', pkg_data)
        shutil.copy2(adapter_dir / 'cordis.patch.yml', dst_dir / 'cordis.patch.yml')
        shutil.copy2(adapter_dir / 'index.js', dst_dir / 'index.js')
        idx_data = json.loads((adapter_dir / 'plugin-index.json').read_text(encoding='utf-8'))
        for p in idx_data.get('plugins') or []:
            p['homepage'] = meta['homepage']
            p['author'] = meta['author']['name']
            if isinstance(p.get('description'), dict):
                p['description']['en'] = meta['shortDescription']
            for v in p.get('versions') or []:
                if 'version' in v:
                    v['version'] = CORE_VERSION
        write_json(dst_dir / 'plugin-index.json', idx_data)
        readme = ROOT / 'README.md'
        if readme.is_file():
            shutil.copy2(readme, dst_dir / 'README.md')
        else:
            (dst_dir / 'README.md').write_text('# dsh-plugin-insightpro\n', encoding='utf-8')

    else:
        raise ValueError(f'Unknown harness: {harness}')

    if (ROOT / 'LICENSE').is_file():
        shutil.copy2(ROOT / 'LICENSE', dst_dir / 'LICENSE')

    file_hashes = {}
    for p in sorted(dst_dir.rglob('*')):
        if p.is_file():
            rel = str(p.relative_to(dst_dir))
            if rel.endswith('build_manifest.json'):
                continue
            file_hashes[rel] = hashlib.sha256(p.read_bytes()).hexdigest()

    manifest = {
        'core_version': CORE_VERSION,
        'schema_version': SCHEMA_VERSION,
        'adapter': harness,
        'adapter_version': CORE_VERSION,
        'source_tree_sha256': compute_source_tree_sha256(harness),
        'git_head': head,
        'git_dirty': dirty,
        'files': file_hashes,
    }
    res_dir = skill_dst / 'resources'
    res_dir.mkdir(parents=True, exist_ok=True)
    write_json(res_dir / 'build_manifest.json', manifest)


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
    for harness in TARGETS:
        rel = TARGETS[harness].relative_to(PLUGINS)
        build_target(harness, plugins_root / rel, head, dirty, meta)
    sync_marketplaces(root_dir, meta)


def _snapshot_tree(base_dir):
    files = {}
    for p in sorted(base_dir.rglob('*')):
        if not p.is_file():
            continue
        if '__pycache__' in p.parts or p.suffix in ('.pyc', '.pyo'):
            continue
        rel = str(p.relative_to(base_dir))
        if rel.endswith('build_manifest.json'):
            data = json.loads(p.read_text(encoding='utf-8'))
            # git_head / git_dirty describe working-tree state at build time; source_tree_sha256 stays strictly checked.
            data.pop('git_head', None)
            data.pop('git_dirty', None)
            files[rel] = json.dumps(data, sort_keys=True).encode('utf-8')
        else:
            files[rel] = p.read_bytes()
    return files


def check_all():
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        tmp_plugins = tmp_path / 'plugins'
        (tmp_path / '.claude-plugin').mkdir()
        (tmp_path / '.agents' / 'plugins').mkdir(parents=True)
        build_all(plugins_root=tmp_plugins, root_dir=tmp_path)

        mismatches = []
        for harness, live_dir in TARGETS.items():
            if not live_dir.is_dir():
                mismatches.append(f'Missing generated directory: {live_dir}')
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
            print('packaging/build.py --check failed:', file=sys.stderr)
            for m in mismatches:
                print(f'  - {m}', file=sys.stderr)
            return 1
        print('All 4 harness packages and marketplaces match core/ + integrations/.')
        return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--check', action='store_true', help='verify generated plugins match sources without writing')
    args = ap.parse_args()
    if args.check:
        return check_all()
    build_all()
    print(f'Built 4 harness packages (v{CORE_VERSION}) into {PLUGINS}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
