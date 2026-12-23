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
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit
import zipfile

ROOT = Path(__file__).resolve().parent.parent
CORE = ROOT / 'core'
PLUGINS = ROOT / 'plugins'
SCRIPTS = ROOT / 'scripts'
MARKETPLACE_CONFIG_PATH = SCRIPTS / 'marketplace_config.json'

if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))

from insightpro_core import CORE_VERSION, SCHEMA_VERSION  # noqa: E402

TARGETS = {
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

MARKETPLACE_PATHS = (
    '.claude-plugin/marketplace.json',
    '.cursor-plugin/marketplace.json',
    '.qoder-plugin/marketplace.json',
    '.kimi-code/marketplace.json',
    '.zcode-plugin/marketplace.json',
    '.agents/plugins/marketplace.json',
    '.agents/plugins.json',
    '.antigravity-plugin/marketplace.json',
    '.antigravity-plugin/dist/insightpro.zip',
    '.dsh/plugin-market-index.json',
    'package.json',
)

COMMIT_SHA_RE = re.compile(r'^[0-9a-f]{40}$')
RELEASE_TAG_RE = re.compile(r'^v[0-9A-Za-z._-]+$')
IGNORE_PATTERNS = shutil.ignore_patterns('__pycache__', '*.pyc', '*.pyo', '.DS_Store')


def _ensure_no_symlinks(path, label):
    """Reject symlinks inside source or target plugin directories."""
    if path.is_symlink():
        raise ValueError(f'Symlinked {label} path is not allowed: {path}')
    if not path.is_dir():
        return
    for root, dirs, files in os.walk(path, followlinks=False):
        root_p = Path(root)
        for name in dirs + files:
            candidate = root_p / name
            if candidate.is_symlink():
                raise ValueError(f'Symlinked {label} entry is not allowed: {candidate}')


def load_core_metadata():
    return json.loads((CORE / 'metadata.json').read_text(encoding='utf-8'))


def load_marketplace_config(config_path=MARKETPLACE_CONFIG_PATH):
    cfg = json.loads(config_path.read_text(encoding='utf-8'))
    git_ref = str(cfg.get('gitRef', '')).strip()
    if not git_ref:
        raise ValueError(f'{config_path}: gitRef must be a non-empty string')
    commit = str(cfg.get('dshCommit', '')).strip()
    if not COMMIT_SHA_RE.match(commit):
        raise ValueError(f'{config_path}: dshCommit must be a 40-hex-digit lowercase commit SHA')
    ts = cfg.get('dshPublishTimestamp')
    if isinstance(ts, bool) or not isinstance(ts, int) or ts < 0 or ts >= 10**11:
        raise ValueError(f'{config_path}: dshPublishTimestamp must be an integer Unix seconds in [0, 10^11)')
    agy_src = str(cfg.get('agyArchiveSource', 'raw')).strip().lower()
    if agy_src not in ('raw', 'release'):
        raise ValueError(f"{config_path}: agyArchiveSource must be 'raw' or 'release', got {agy_src!r}")
    agy_tag = str(cfg.get('agyReleaseTag', f'v{CORE_VERSION}')).strip()
    if not RELEASE_TAG_RE.match(agy_tag) or '..' in agy_tag:
        raise ValueError(f'{config_path}: agyReleaseTag must match ^v[0-9A-Za-z._-]+$ without "..", got {agy_tag!r}')
    if agy_src == 'release' and agy_tag != f'v{CORE_VERSION}':
        raise ValueError(
            f"{config_path}: agyReleaseTag ({agy_tag!r}) must match core/VERSION ('v{CORE_VERSION}') "
            "when agyArchiveSource is 'release'"
        )
    return {
        'gitRef': git_ref,
        'dshCommit': commit,
        'dshPublishTimestamp': ts,
        'agyArchiveSource': agy_src,
        'agyReleaseTag': agy_tag,
    }


def _github_owner_repo(repo_url):
    parts = urlsplit(str(repo_url).strip())
    if (
        parts.scheme != 'https'
        or parts.netloc.lower() != 'github.com'
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
    ):
        raise ValueError(f'Expected https://github.com/<owner>/<repo> URL, got {repo_url!r}')
    segs = [s for s in parts.path.strip('/').split('/') if s]
    if len(segs) != 2:
        raise ValueError(f'Expected owner/repo path in {repo_url!r}')
    return segs[0], segs[1]


def _github_raw_base(repo_url, git_ref):
    owner, repo = _github_owner_repo(repo_url)
    return f'https://raw.githubusercontent.com/{owner}/{repo}/{git_ref}'


def _agy_archive_url(repo_url, mp_cfg):
    owner, repo = _github_owner_repo(repo_url)
    if mp_cfg.get('agyArchiveSource', 'raw') == 'release':
        tag = str(mp_cfg.get('agyReleaseTag') or f'v{CORE_VERSION}').strip()
        if not RELEASE_TAG_RE.match(tag) or '..' in tag:
            raise ValueError(f'Invalid agyReleaseTag: {tag!r}')
        return f'https://github.com/{owner}/{repo}/releases/download/{tag}/insightpro.zip'
    git_ref = mp_cfg['gitRef']
    return f'https://raw.githubusercontent.com/{owner}/{repo}/{git_ref}/.antigravity-plugin/dist/insightpro.zip'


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
    _ensure_no_symlinks(path, 'output')
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f'.{path.name}.tmp.{os.getpid()}'
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    os.replace(tmp_path, path)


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
            repo_obj = dict(data['repository'])
            repo_obj['type'] = 'git'
            repo_obj['url'] = f'git+{meta["repository"]}.git'
            data['repository'] = repo_obj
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


def sync_target(harness, dst_dir, meta):
    if not dst_dir.is_dir():
        raise FileNotFoundError(f'Missing plugin adapter directory for {harness}: {dst_dir}')
    _ensure_no_symlinks(dst_dir, f'{harness} plugin directory')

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

    elif harness == 'cursor':
        stamp_manifest(
            dst_dir / '.cursor-plugin' / 'plugin.json',
            meta,
            extra_updates=lambda d: d.update({'displayName': meta['displayName']}),
        )
        for py in (dst_dir / 'hooks').glob('*.py'):
            py.chmod(0o755)

    elif harness == 'qoder':
        stamp_manifest(
            dst_dir / '.qoder-plugin' / 'plugin.json',
            meta,
            extra_updates=lambda d: d.update({'displayName': meta['displayName']}) if 'displayName' in d else None,
        )
        for py in (dst_dir / 'hooks').glob('*.py'):
            py.chmod(0o755)

    elif harness == 'kimi-code':
        def _upd_kimi(d):
            if isinstance(d.get('interface'), dict):
                d['interface']['displayName'] = meta['displayName']
                d['interface']['shortDescription'] = meta['shortDescription']
                d['interface']['longDescription'] = meta['longDescription']
                d['interface']['developerName'] = meta['author']['name']
                d['interface']['websiteURL'] = meta['homepage']

        stamp_manifest(dst_dir / 'kimi.plugin.json', meta, extra_updates=_upd_kimi)
        for py in (dst_dir / 'hooks').glob('*.py'):
            py.chmod(0o755)

    elif harness == 'opencode':
        stamp_manifest(
            dst_dir / 'package.json',
            meta,
            extra_updates=lambda d: d.update({'description': f'OpenCode v2 plugin: {meta["shortDescription"]}'}),
        )
        for py in (dst_dir / 'hooks').glob('*.py'):
            py.chmod(0o755)

    elif harness == 'pi':
        def _upd_pi(d):
            d['description'] = f'Pi package: {meta["shortDescription"]}'
            d['keywords'] = ['pi-package', *[k for k in meta.get('keywords', []) if k != 'pi-package']]

        stamp_manifest(dst_dir / 'package.json', meta, extra_updates=_upd_pi)
        for py in (dst_dir / 'hooks').glob('*.py'):
            py.chmod(0o755)

    elif harness == 'infinity':
        stamp_manifest(dst_dir / 'plugin.json', meta)
        mcp_script = dst_dir / 'mcp_server.py'
        if mcp_script.is_file():
            mcp_script.chmod(0o755)

    elif harness == 'zcode':
        def _upd_zcode(d):
            if isinstance(d.get('description_i18n'), dict):
                d['description_i18n']['en'] = meta['description']

        stamp_manifest(dst_dir / '.zcode-plugin' / 'plugin.json', meta, extra_updates=_upd_zcode)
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
        'files': file_hashes,
    }
    write_json(skill_dst / 'resources' / 'build_manifest.json', manifest)


def build_agy_archive(agy_plugin_dir, zip_path):
    """Build a deterministic `.zip` archive of the packaged AGY plugin and return `(zip_path, sha256_hex)`."""
    _ensure_no_symlinks(zip_path, 'archive')
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    files = []
    for p in sorted(agy_plugin_dir.rglob('*')):
        if not p.is_file() or '__pycache__' in p.parts or p.suffix in ('.pyc', '.pyo') or p.name == '.DS_Store':
            continue
        files.append((p.relative_to(agy_plugin_dir).as_posix(), p))
    files.sort(key=lambda item: item[0])

    tmp_zip = zip_path.parent / f'.{zip_path.name}.tmp.{os.getpid()}'
    with zipfile.ZipFile(tmp_zip, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for rel, src_path in files:
            zi = zipfile.ZipInfo(rel, date_time=(1980, 1, 1, 0, 0, 0))
            zi.compress_type = zipfile.ZIP_DEFLATED
            is_exec = (rel.startswith('hooks/') and rel.endswith('.py')) or rel == 'skills/insightpro/scripts/insightpro_cli.py'
            mode = 0o755 if is_exec else 0o644
            zi.external_attr = (0o100000 | mode) << 16
            zf.writestr(zi, src_path.read_bytes())
    os.replace(tmp_zip, zip_path)

    return zip_path, hashlib.sha256(zip_path.read_bytes()).hexdigest()


def sync_marketplaces(root_dir=ROOT, plugins_root=PLUGINS, meta=None, mp_cfg=None):
    meta = meta or load_core_metadata()
    mp_cfg = mp_cfg or load_marketplace_config()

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

    # Cursor plugin marketplace (.cursor-plugin/marketplace.json, strict additionalProperties: false)
    cursor_mp = root_dir / '.cursor-plugin' / 'marketplace.json'
    write_json(
        cursor_mp,
        {
            'name': meta['name'],
            'owner': {'name': meta['author']['name']},
            'metadata': {
                'description': meta['shortDescription'],
            },
            'plugins': [
                {
                    'name': meta['name'],
                    'source': 'plugins/cursor/insightpro',
                    'description': meta['shortDescription'],
                }
            ],
        },
    )

    qoder_mp = root_dir / '.qoder-plugin' / 'marketplace.json'
    write_json(
        qoder_mp,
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
                    'source': './plugins/qoder/insightpro',
                    'version': CORE_VERSION,
                    'description': meta['shortDescription'],
                }
            ],
        },
    )

    kimi_owner, kimi_repo = _github_owner_repo(meta['repository'])
    kimi_mp = root_dir / '.kimi-code' / 'marketplace.json'
    write_json(
        kimi_mp,
        {
            'version': '2',
            'plugins': [
                {
                    'id': meta['name'],
                    'displayName': meta['displayName'],
                    'source': f'https://github.com/{kimi_owner}/{kimi_repo}/tree/{mp_cfg["gitRef"]}/plugins/kimi-code/insightpro',
                }
            ],
        },
    )

    zcode_manifest = json.loads(
        (plugins_root / 'zcode' / 'insightpro' / '.zcode-plugin' / 'plugin.json').read_text(encoding='utf-8')
    )
    zcode_i18n = zcode_manifest.get('description_i18n')
    if not isinstance(zcode_i18n, dict) or not zcode_i18n.get('en') or not zcode_i18n.get('zh-CN'):
        raise ValueError('plugins/zcode/insightpro/.zcode-plugin/plugin.json must define description_i18n.en and zh-CN')
    zcode_owner, zcode_repo = _github_owner_repo(meta['repository'])
    zcode_mp = root_dir / '.zcode-plugin' / 'marketplace.json'
    write_json(
        zcode_mp,
        {
            'name': meta['name'],
            'description': meta['shortDescription'],
            'description_i18n': {
                'en': meta['shortDescription'],
                'zh-CN': 'InsightPro AI 科研知识库与三层校验构思插件市场。',
            },
            'owner': {'name': meta['author']['name']},
            'plugins': [
                {
                    'name': meta['name'],
                    'version': CORE_VERSION,
                    'description': meta['description'],
                    'description_i18n': dict(zcode_i18n),
                    'author': dict(meta['author']),
                    'category': 'productivity',
                    'keywords': list(meta.get('keywords', [])),
                    'source': {
                        'source': 'github',
                        'repo': f'{zcode_owner}/{zcode_repo}',
                        'path': 'plugins/zcode/insightpro',
                    },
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

    # AGY workspace discovery manifest (.agents/plugins.json)
    agy_workspace_plugins = root_dir / '.agents' / 'plugins.json'
    write_json(
        agy_workspace_plugins,
        {
            'entries': [
                {'path': 'plugins/agy'},
            ],
        },
    )

    # AGY remote marketplace catalog + deterministic archive
    agy_plugin_dir = plugins_root / 'agy' / 'insightpro'
    agy_zip_path = root_dir / '.antigravity-plugin' / 'dist' / 'insightpro.zip'
    _, agy_zip_sha256 = build_agy_archive(agy_plugin_dir, agy_zip_path)
    agy_archive_url = _agy_archive_url(meta['repository'], mp_cfg)
    agy_mp = root_dir / '.antigravity-plugin' / 'marketplace.json'
    write_json(
        agy_mp,
        {
            'name': meta['name'],
            'displayName': meta['displayName'],
            'description': meta['shortDescription'],
            'owner': {'name': meta['author']['name']},
            'metadata': {
                'version': CORE_VERSION,
                'description': meta['shortDescription'],
            },
            'plugins': [
                {
                    'name': meta['name'],
                    'displayName': meta['displayName'],
                    'version': CORE_VERSION,
                    'description': meta['shortDescription'],
                    'author': dict(meta['author']),
                    'homepage': meta['homepage'],
                    'repository': meta['repository'],
                    'source': {
                        'type': 'archive',
                        'url': agy_archive_url,
                        'sha256': agy_zip_sha256,
                    },
                }
            ],
        },
    )

    # DSH Format 1 plugin market index (.dsh/plugin-market-index.json)
    dsh_pkg_path = plugins_root / 'dsh' / 'insightpro' / 'package.json'
    dsh_pkg = json.loads(dsh_pkg_path.read_text(encoding='utf-8'))
    dsh_repo_dir = (
        dsh_pkg.get('repository', {}).get('directory')
        if isinstance(dsh_pkg.get('repository'), dict)
        else None
    ) or 'plugins/dsh/insightpro'
    dsh_engine = dsh_pkg.get('engines', {}).get('dsh')
    if not dsh_engine:
        raise ValueError(f'{dsh_pkg_path}: missing engines.dsh range')

    dsh_index = root_dir / '.dsh' / 'plugin-market-index.json'
    write_json(
        dsh_index,
        {
            'format': 1,
            'title': {
                'en': 'InsightPro DSH Plugin Market',
                'zh-cn': 'InsightPro DSH 插件市场',
            },
            'description': {
                'en': 'Official DeepSeek Harness (DSH) plugin index for InsightPro.',
                'zh-cn': 'InsightPro 的官方 DeepSeek Harness (DSH) 插件索引。',
            },
            'metadata': {
                'categories': {
                    'research': {
                        'title': {'en': 'Research & Literature', 'zh-cn': '科研与文献'},
                    },
                },
                'labels': {
                    'official': {
                        'title': {'en': 'Official', 'zh-cn': '官方'},
                    },
                },
                'sortKeys': {},
            },
            'plugins': [
                {
                    'name': dsh_pkg['name'],
                    'title': {'en': meta['displayName'], 'zh-cn': meta['displayName']},
                    'description': {
                        'en': meta['shortDescription'],
                        'zh-cn': '科研领域检索、洞察与开放问题分析、文献查新与三层确定性校验工作流',
                    },
                    'author': meta['author']['name'],
                    'homepage': meta['homepage'],
                    'repository': {
                        'url': meta['repository'],
                        'directory': dsh_repo_dir,
                    },
                    'metadata': {
                        'category': 'research',
                        'keywords': list(meta.get('keywords', [])),
                        'labels': ['official'],
                    },
                    'versions': [
                        {
                            'version': dsh_pkg['version'],
                            'publishTimestamp': mp_cfg['dshPublishTimestamp'],
                            'source': {
                                'type': 'git',
                                'url': meta['repository'],
                                'commit': mp_cfg['dshCommit'],
                                'path': dsh_repo_dir,
                            },
                            'engines': {
                                'dsh': dsh_engine,
                            },
                        },
                    ],
                },
            ],
        },
    )

    # Root Pi package manifest so `pi install git:github.com/liuhanzuo/InsightPro-plugins` works out of the box.
    write_json(
        root_dir / 'package.json',
        {
            'name': 'insightpro-plugins',
            'private': True,
            'version': CORE_VERSION,
            'description': f'Pi package: {meta["shortDescription"]}',
            'license': meta['license'],
            'homepage': meta['homepage'],
            'repository': {
                'type': 'git',
                'url': f'git+{meta["repository"]}.git',
            },
            'keywords': ['pi-package', *[k for k in meta.get('keywords', []) if k != 'pi-package']],
            'pi': {
                'extensions': ['./plugins/pi/insightpro/extensions/insightpro.js'],
                'skills': ['./plugins/pi/insightpro/skills'],
            },
        },
    )


def pin_dsh_commit(config_path=MARKETPLACE_CONFIG_PATH):
    """Pin `dshCommit` and `dshPublishTimestamp` to the latest clean commit touching `plugins/dsh/insightpro`."""
    status = subprocess.check_output(
        ['git', '-C', str(ROOT), 'status', '--porcelain', '--', 'plugins/dsh/insightpro'],
        text=True,
    ).strip()
    if status:
        raise RuntimeError(
            'plugins/dsh/insightpro has uncommitted changes; commit them before running --pin-dsh-commit:\n'
            + status
        )
    out = subprocess.check_output(
        ['git', '-C', str(ROOT), 'log', '-n', '1', '--format=%H:%ct', '--', 'plugins/dsh/insightpro'],
        text=True,
    ).strip()
    if ':' not in out:
        raise RuntimeError(f'Unexpected git log output while pinning DSH commit: {out!r}')
    commit_sha, ts_str = out.split(':', 1)
    commit_sha = commit_sha.strip()
    publish_ts = int(ts_str.strip())
    if not COMMIT_SHA_RE.match(commit_sha):
        raise RuntimeError(f'Invalid commit SHA from git log: {commit_sha!r}')

    cfg = load_marketplace_config(config_path)
    cfg['dshCommit'] = commit_sha
    cfg['dshPublishTimestamp'] = publish_ts
    write_json(config_path, cfg)
    sync_marketplaces(ROOT, PLUGINS, load_core_metadata(), cfg)
    return commit_sha, publish_ts


def build_all(plugins_root=PLUGINS, root_dir=ROOT):
    _ensure_no_symlinks(CORE, 'core')
    meta = load_core_metadata()
    mp_cfg = load_marketplace_config()
    for harness, target in TARGETS.items():
        rel = target.relative_to(PLUGINS)
        sync_target(harness, plugins_root / rel, meta)
    sync_marketplaces(root_dir, plugins_root, meta, mp_cfg)


def _snapshot_tree(base_dir):
    files = {}
    for p in sorted(base_dir.rglob('*')):
        if not p.is_file():
            continue
        if '__pycache__' in p.parts or p.suffix in ('.pyc', '.pyo') or p.name == '.DS_Store':
            continue
        rel = p.relative_to(base_dir).as_posix()
        files[rel] = p.read_bytes()
    return files


def check_all():
    _ensure_no_symlinks(CORE, 'core')
    meta = load_core_metadata()
    mp_cfg = load_marketplace_config()
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        tmp_plugins = tmp_path / 'plugins'
        (tmp_path / '.claude-plugin').mkdir()
        (tmp_path / '.agents' / 'plugins').mkdir(parents=True)

        # Copy only hand-written adapter files into temp targets, then sync Core fresh
        for harness, live_dir in TARGETS.items():
            _ensure_no_symlinks(live_dir, f'{harness} plugin directory')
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
            sync_target(harness, tmp_dst, meta)

        sync_marketplaces(tmp_path, tmp_plugins, meta, mp_cfg)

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

        for mp_rel in MARKETPLACE_PATHS:
            live_mp = ROOT / mp_rel
            gen_mp = tmp_path / mp_rel
            if not live_mp.is_file() or live_mp.read_bytes() != gen_mp.read_bytes():
                mismatches.append(f'{mp_rel} is out of date')

        if mismatches:
            print('scripts/build.py --check failed:', file=sys.stderr)
            for m in mismatches:
                print(f'  - {m}', file=sys.stderr)
            return 1
        print(f'All {len(TARGETS)} harness packages and marketplaces match core/ + adapter manifests.')
        return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument('--check', action='store_true', help='verify plugins and marketplaces match core/ without writing')
    mode.add_argument(
        '--pin-dsh-commit',
        action='store_true',
        help='pin scripts/marketplace_config.json + .dsh/plugin-market-index.json to latest committed DSH bundle',
    )
    args = ap.parse_args()
    if args.check:
        return check_all()
    if args.pin_dsh_commit:
        sha, ts = pin_dsh_commit()
        print(f'Pinned DSH market index to {sha} (publishTimestamp={ts})')
        return 0
    build_all()
    print(f'Synced {len(TARGETS)} harness packages (v{CORE_VERSION}) and all marketplaces in {PLUGINS}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
