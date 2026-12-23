#!/usr/bin/env python3
"""Zero-dependency stdio MCP server exposing InsightPro Core CLI to Infinity Code.

Implements newline-delimited JSON-RPC 2.0 matching `infinity-mcp-bridge`
(`initialize`, `notifications/initialized`, `ping`, `tools/list`, `tools/call`).
Python 3.9+ standard library only; never writes logs to stdout (stderr only).
"""
import errno
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

PLUGIN_ROOT = Path(__file__).resolve().parent
SCRIPTS_DIR = PLUGIN_ROOT / 'skills' / 'insightpro' / 'scripts'
CLI_PATH = SCRIPTS_DIR / 'insightpro_cli.py'
PLUGIN_MANIFEST_PATH = PLUGIN_ROOT / 'plugin.json'
VERSION_PATH = SCRIPTS_DIR / 'VERSION'

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from insightpro_core.artifacts.store import TaskStore  # noqa: E402

SUPPORTED_PROTOCOL_VERSIONS = ('2024-11-05', '2025-03-26', '2025-06-18')
DEFAULT_PROTOCOL_VERSION = '2024-11-05'
DEFAULT_SUBPROCESS_TIMEOUT = 120
MAX_SUBPROCESS_TIMEOUT = 240
MAX_ARTIFACT_BYTES = 512 * 1024
DEFAULT_ARTIFACT_MAX_CHARS = 32000
MAX_ARTIFACT_CHARS = 200000
_ALLOWED_ARTIFACT_DIRS = frozenset(('ideas', 'reviews', 'blueprints', 'validation', 'outputs'))

JSONRPC_PARSE_ERROR = -32700
JSONRPC_INVALID_REQUEST = -32600
JSONRPC_METHOD_NOT_FOUND = -32601
JSONRPC_INVALID_PARAMS = -32602
JSONRPC_INTERNAL_ERROR = -32603


def _load_server_version():
    if PLUGIN_MANIFEST_PATH.is_file():
        try:
            data = json.loads(PLUGIN_MANIFEST_PATH.read_text(encoding='utf-8'))
            ver = str(data.get('version') or '').strip()
            if ver:
                return ver
        except (OSError, ValueError):
            pass
    if VERSION_PATH.is_file():
        try:
            ver = VERSION_PATH.read_text(encoding='utf-8').strip()
            if ver:
                return ver
        except OSError:
            pass
    return '0.0.0'


def _obj_schema(properties, required=()):
    schema = {
        'type': 'object',
        'properties': properties,
        'additionalProperties': False,
    }
    if required:
        schema['required'] = list(required)
    return schema


def _common_props():
    return {
        'base': {'type': 'string', 'description': 'Override InsightPro API root URL.'},
        'kb': {'type': 'string', 'description': 'Local InsightPro KB directory or kb.sqlite path.'},
        'federate': {'type': 'boolean', 'description': 'Combine local KB with remote InsightPro API.'},
        'lang': {'type': 'string', 'enum': ['en', 'zh'], 'description': 'Response language (en or zh).'},
        'json': {'type': 'boolean', 'description': 'Return raw JSON output when supported.'},
        'width': {'type': 'integer', 'minimum': 0, 'description': 'Max chars per text field (0 = unlimited).'},
        'timeout': {'type': 'integer', 'minimum': 1, 'maximum': 180, 'description': 'HTTP timeout in seconds.'},
        'task_dir': {'type': 'string', 'description': 'Absolute task directory for evidence logging and artifacts.'},
        'task_id': {'type': 'string', 'description': 'Task ID resolved under tasks_root.'},
        'tasks_root': {'type': 'string', 'description': 'Root directory containing task folders (.insightpro/tasks).'},
        'actor': {'type': 'string', 'description': 'Actor/worker shard identifier (default: main).'},
        'no_log': {'type': 'boolean', 'description': 'Disable evidence disk logging.'},
    }


def _merge_props(*dicts):
    out = {}
    for d in dicts:
        out.update(d)
    return out


def _append_common_flags(argv, args):
    for key, flag in (
        ('base', '--base'),
        ('kb', '--kb'),
        ('lang', '--lang'),
        ('task_dir', '--task-dir'),
        ('task_id', '--task-id'),
        ('tasks_root', '--tasks-root'),
        ('actor', '--actor'),
    ):
        val = args.get(key)
        if val is not None:
            argv.append(f'{flag}={val}')
    for key, flag in (
        ('width', '--width'),
        ('timeout', '--timeout'),
    ):
        val = args.get(key)
        if val is not None:
            argv.append(f'{flag}={val}')
    for key, flag in (
        ('federate', '--federate'),
        ('json', '--json'),
        ('no_log', '--no-log'),
    ):
        if args.get(key) is True:
            argv.append(flag)


def _append_opt_flags(argv, args, mapping):
    for key, flag in mapping:
        val = args.get(key)
        if val is not None:
            if isinstance(val, bool):
                if val:
                    argv.append(flag)
            elif isinstance(val, list):
                for item in val:
                    argv.append(f'{flag}={item}')
            else:
                argv.append(f'{flag}={val}')


def _build_stats(args):
    return ['stats'], None


def _build_domains(args):
    argv = ['domains']
    _append_opt_flags(argv, args, [('limit', '--limit'), ('evidence', '--evidence')])
    argv.extend(['--', args['query']])
    return argv, None


def _build_overview(args):
    argv = ['domain']
    _append_opt_flags(argv, args, [('limit', '--limit')])
    argv.extend(['--', args['domain_id']])
    return argv, None


def _build_entries(kind):
    def _builder(args):
        argv = ['entries', f'--kind={kind}']
        _append_opt_flags(
            argv,
            args,
            [
                ('q', '--q'),
                ('mode', '--mode'),
                ('sort', '--sort'),
                ('limit', '--limit'),
                ('offset', '--offset'),
                ('after', '--after'),
            ],
        )
        argv.extend(['--', args['domain_id']])
        return argv, None

    return _builder


def _build_semantic(args):
    argv = ['semantic']
    _append_opt_flags(
        argv,
        args,
        [('kind', '--kind'), ('domain', '--domain'), ('sort', '--sort'), ('limit', '--limit')],
    )
    argv.extend(['--', args['query']])
    return argv, None


def _build_search(args):
    argv = ['search']
    _append_opt_flags(
        argv,
        args,
        [
            ('kind', '--kind'),
            ('domain', '--domain'),
            ('mode', '--mode'),
            ('fields', '--fields'),
            ('sort', '--sort'),
            ('limit', '--limit'),
            ('offset', '--offset'),
        ],
    )
    argv.extend(['--', args['query']])
    return argv, None


def _build_entry(args):
    argv = ['entry']
    _append_opt_flags(argv, args, [('members', '--members'), ('papers', '--papers')])
    argv.extend(['--', args['entry_id']])
    return argv, None


def _build_paper(args):
    return ['paper', '--', str(args['paper_id'])], None


def _build_web_search(args):
    argv = ['web-search']
    _append_opt_flags(argv, args, [('source', '--source'), ('sort', '--sort'), ('limit', '--limit')])
    argv.extend(['--', args['query']])
    return argv, None


def _build_web_citing(args):
    argv = ['web-citing']
    _append_opt_flags(argv, args, [('limit', '--limit')])
    argv.extend(['--', args['ref']])
    return argv, None


def _build_web_fetch(args):
    argv = ['web-fetch']
    _append_opt_flags(argv, args, [('start', '--start'), ('chars', '--chars'), ('find', '--find')])
    argv.extend(['--', args['url']])
    return argv, None


def _build_task_status(args):
    return ['task-status'], None


def _build_init_task(args):
    harness = args.get('harness') if args.get('harness') is not None else 'infinity'
    argv = ['init-task', f'--question={args["question"]}', f'--harness={harness}']
    _append_opt_flags(
        argv,
        args,
        [
            ('scope', '--scope'),
            ('mode', '--mode'),
            ('knowledge_mode', '--knowledge-mode'),
            ('domain', '--domain'),
            ('cross_domain', '--cross-domain'),
            ('model', '--model'),
        ],
    )
    return argv, None


def _build_worker_brief(args):
    argv = ['worker-brief']
    _append_opt_flags(
        argv,
        args,
        [
            ('role', '--role'),
            ('focus', '--focus'),
            ('assignment', '--assignment'),
            ('expected_return', '--expected-return'),
            ('access', '--access'),
            ('override_strict_single', '--override-strict-single'),
        ],
    )
    return argv, None


def _build_register_evidence(args):
    argv = ['register-evidence', f'--source-type={args["source_type"]}', f'--title={args["title"]}']
    _append_opt_flags(
        argv,
        args,
        [
            ('url', '--url'),
            ('content', '--content'),
            ('content_file', '--content-file'),
            ('verification_level', '--verification-level'),
        ],
    )
    if args.get('metadata') is not None:
        argv.append(f'--metadata={json.dumps(args["metadata"], ensure_ascii=False)}')
    return argv, None


def _build_save_idea(args):
    argv = ['save-idea', '--file', '-']
    _append_opt_flags(
        argv,
        args,
        [
            ('idea_id', '--idea-id'),
            ('parent_version', '--parent-version'),
            ('require_web_crosscheck', '--require-web-crosscheck'),
            ('allow_missing_entry_ids', '--allow-missing-entry-ids'),
            ('min_fetched_works', '--min-fetched-works'),
        ],
    )
    return argv, json.dumps(args['idea'], ensure_ascii=False)


def _build_save_review(args):
    argv = ['save-review', '--file', '-']
    _append_opt_flags(
        argv,
        args,
        [
            ('review_id', '--review-id'),
            ('require_web_crosscheck', '--require-web-crosscheck'),
            ('allow_missing_entry_ids', '--allow-missing-entry-ids'),
            ('min_fetched_works', '--min-fetched-works'),
            ('strict_collaboration', '--strict-collaboration'),
        ],
    )
    return argv, json.dumps(args['review'], ensure_ascii=False)


def _build_save_blueprint(args):
    argv = ['save-blueprint', '--file', '-']
    _append_opt_flags(
        argv,
        args,
        [
            ('blueprint_id', '--blueprint-id'),
            ('source_idea_id', '--source-idea-id'),
            ('source_version', '--source-version'),
            ('parent_version', '--parent-version'),
        ],
    )
    return argv, json.dumps(args['blueprint'], ensure_ascii=False)


def _build_validate(args):
    if args.get('version') is not None and not (args.get('idea_id') or args.get('blueprint_id')):
        raise ValueError('version requires idea_id or blueprint_id')
    if args.get('kind') is not None and args.get('kind') != 'auto' and not args.get('file'):
        raise ValueError('kind requires file')
    targets = [k for k in ('idea_id', 'blueprint_id', 'review_id', 'file') if args.get(k) is not None]
    if len(targets) > 1:
        raise ValueError('Specify at most one of idea_id, blueprint_id, review_id, or file')
    argv = ['validate']
    _append_opt_flags(
        argv,
        args,
        [
            ('idea_id', '--idea-id'),
            ('blueprint_id', '--blueprint-id'),
            ('review_id', '--review-id'),
            ('file', '--file'),
            ('version', '--version'),
            ('kind', '--kind'),
            ('require_web_crosscheck', '--require-web-crosscheck'),
            ('allow_missing_entry_ids', '--allow-missing-entry-ids'),
            ('min_fetched_works', '--min-fetched-works'),
            ('strict_collaboration', '--strict-collaboration'),
        ],
    )
    return argv, None


def _build_export(args):
    argv = ['export']
    _append_opt_flags(argv, args, [('idea_id', '--idea-id')])
    return argv, None


def _handle_read_task_artifact(args):
    task_dir_raw = args['task_dir']
    rel_raw = args['relative_path']
    max_chars = args.get('max_chars', DEFAULT_ARTIFACT_MAX_CHARS)

    if '\x00' in task_dir_raw or '\x00' in rel_raw or '\\' in rel_raw:
        return None, (JSONRPC_INVALID_PARAMS, 'Invalid path characters in task_dir or relative_path')
    if not os.path.isabs(task_dir_raw):
        return None, (JSONRPC_INVALID_PARAMS, 'task_dir must be an absolute path')
    if rel_raw.startswith('/'):
        return None, (JSONRPC_INVALID_PARAMS, 'relative_path must be relative to task_dir')
    parts = rel_raw.split('/')
    if any(p in ('', '.', '..') for p in parts) or ':' in parts[0]:
        return None, (JSONRPC_INVALID_PARAMS, 'relative_path must not contain empty, ".", "..", or drive segments')

    allowed = (
        parts == ['task.json']
        or (len(parts) >= 2 and parts[0] in _ALLOWED_ARTIFACT_DIRS)
        or (len(parts) >= 3 and parts[0] == 'evidence' and parts[1] == 'shards')
    )
    if not allowed:
        return None, (
            JSONRPC_INVALID_PARAMS,
            'relative_path must be task.json or under ideas/, reviews/, blueprints/, validation/, outputs/, or evidence/shards/',
        )

    task_dir_path = Path(task_dir_raw)
    if task_dir_path.is_symlink():
        return None, (JSONRPC_INVALID_PARAMS, 'task_dir must not be a symlink')
    try:
        base = task_dir_path.resolve(strict=True)
    except OSError:
        return {'content': [{'type': 'text', 'text': f'task_dir not found: {task_dir_raw}'}], 'isError': True}, None
    if not base.is_dir():
        return {'content': [{'type': 'text', 'text': f'task_dir is not a directory: {task_dir_raw}'}], 'isError': True}, None

    if not TaskStore.is_insightpro_task_dir(str(base)):
        return None, (
            JSONRPC_INVALID_PARAMS,
            'task_dir is not an authentic InsightPro task directory (expected tasks/<task_id>/ with valid task.json)',
        )

    dir_flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    leaf_flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    cur_fd = None
    fd = None
    try:
        cur_fd = os.open(str(base), dir_flags)
        for seg in parts[:-1]:
            try:
                next_fd = os.open(seg, dir_flags, dir_fd=cur_fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    return None, (JSONRPC_INVALID_PARAMS, 'Symlinks or non-directory segments are not permitted in task artifact paths')
                if exc.errno == errno.ENOENT:
                    return {'content': [{'type': 'text', 'text': f'Artifact not found: {rel_raw}'}], 'isError': True}, None
                return {'content': [{'type': 'text', 'text': f'Cannot traverse artifact path {rel_raw}: {exc}'}], 'isError': True}, None
            os.close(cur_fd)
            cur_fd = next_fd
        try:
            fd = os.open(parts[-1], leaf_flags, dir_fd=cur_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return None, (JSONRPC_INVALID_PARAMS, 'Symlinks are not permitted in task artifact paths')
            if exc.errno == errno.ENOENT:
                return {'content': [{'type': 'text', 'text': f'Artifact not found: {rel_raw}'}], 'isError': True}, None
            return {'content': [{'type': 'text', 'text': f'Cannot open artifact {rel_raw}: {exc}'}], 'isError': True}, None

        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return {'content': [{'type': 'text', 'text': f'Artifact is not a regular file: {rel_raw}'}], 'isError': True}, None
        if st.st_size > MAX_ARTIFACT_BYTES:
            return (
                {'content': [{'type': 'text', 'text': f'Artifact exceeds {MAX_ARTIFACT_BYTES} byte read limit: {rel_raw}'}], 'isError': True},
                None,
            )
        chunks = []
        total = 0
        while True:
            buf = os.read(fd, 65536)
            if not buf:
                break
            total += len(buf)
            if total > MAX_ARTIFACT_BYTES:
                return (
                    {'content': [{'type': 'text', 'text': f'Artifact exceeds {MAX_ARTIFACT_BYTES} byte read limit: {rel_raw}'}], 'isError': True},
                    None,
                )
            chunks.append(buf)
    except OSError as exc:
        return {'content': [{'type': 'text', 'text': f'Cannot read artifact {rel_raw}: {exc}'}], 'isError': True}, None
    finally:
        if fd is not None:
            os.close(fd)
        if cur_fd is not None:
            os.close(cur_fd)

    text = b''.join(chunks).decode('utf-8', errors='replace')
    if len(text) > max_chars:
        text = text[:max_chars] + f'\n...[truncated to {max_chars} chars of {len(text)}]...'
    return {'content': [{'type': 'text', 'text': text}], 'isError': False}, None


def _build_tool_specs():
    common = _common_props()
    entry_list_props = {
        'domain_id': {'type': 'string', 'minLength': 1, 'description': 'InsightPro domain ID.'},
        'q': {'type': 'string', 'description': 'Optional lexical filter query.'},
        'mode': {'type': 'string', 'enum': ['all', 'any'], 'description': 'Lexical match mode.'},
        'sort': {'type': 'string', 'enum': ['id', 'relevance', 'paper_count'], 'description': 'Result sort order.'},
        'limit': {'type': 'integer', 'minimum': 1, 'maximum': 200, 'description': 'Maximum entries to return.'},
        'offset': {'type': 'integer', 'minimum': 0, 'description': 'Pagination offset.'},
        'after': {'type': 'string', 'description': 'Opaque pagination cursor.'},
    }
    specs = [
        (
            'insightpro_stats',
            'Query live InsightPro corpus counts (domains, insights, problems, papers, source cards).',
            _obj_schema(common),
            _build_stats,
        ),
        (
            'insightpro_domains',
            'Rank research domains semantically for a plain-language or technical query.',
            _obj_schema(
                _merge_props(
                    {
                        'query': {'type': 'string', 'minLength': 1, 'description': 'Search query for matching domains.'},
                        'limit': {'type': 'integer', 'minimum': 1, 'maximum': 50, 'description': 'Max domains to return.'},
                        'evidence': {'type': 'integer', 'minimum': 0, 'maximum': 20, 'description': 'Supporting entries per domain.'},
                    },
                    common,
                ),
                required=('query',),
            ),
            _build_domains,
        ),
        (
            'insightpro_overview',
            'Retrieve a domain overview with top distilled insights and open problems.',
            _obj_schema(
                _merge_props(
                    {
                        'domain_id': {'type': 'string', 'minLength': 1, 'description': 'InsightPro domain ID.'},
                        'limit': {'type': 'integer', 'minimum': 1, 'maximum': 50, 'description': 'Top items per section.'},
                    },
                    common,
                ),
                required=('domain_id',),
            ),
            _build_overview,
        ),
        (
            'insightpro_insights',
            'List distilled insights within a specific InsightPro domain.',
            _obj_schema(_merge_props(entry_list_props, common), required=('domain_id',)),
            _build_entries('insight'),
        ),
        (
            'insightpro_problems',
            'List open problems within a specific InsightPro domain.',
            _obj_schema(_merge_props(entry_list_props, common), required=('domain_id',)),
            _build_entries('problem'),
        ),
        (
            'insightpro_semantic',
            'Run semantic search across InsightPro insights and/or problems.',
            _obj_schema(
                _merge_props(
                    {
                        'query': {'type': 'string', 'minLength': 1, 'description': 'Semantic search query.'},
                        'kind': {'type': 'string', 'enum': ['insight', 'problem'], 'description': 'Filter by entry kind.'},
                        'domain': {'type': 'string', 'description': 'Restrict to a domain ID.'},
                        'sort': {'type': 'string', 'enum': ['relevance', 'paper_count'], 'description': 'Sort order.'},
                        'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100, 'description': 'Max results.'},
                    },
                    common,
                ),
                required=('query',),
            ),
            _build_semantic,
        ),
        (
            'insightpro_search',
            'Run lexical BM25 search across InsightPro insights and problems.',
            _obj_schema(
                _merge_props(
                    {
                        'query': {'type': 'string', 'minLength': 1, 'description': 'Lexical search query.'},
                        'kind': {'type': 'string', 'enum': ['insight', 'problem'], 'description': 'Filter by entry kind.'},
                        'domain': {'type': 'string', 'description': 'Restrict to a domain ID.'},
                        'mode': {'type': 'string', 'enum': ['all', 'any'], 'description': 'Term match mode.'},
                        'fields': {'type': 'string', 'description': 'Comma-separated fields to search.'},
                        'sort': {'type': 'string', 'enum': ['id', 'relevance', 'paper_count'], 'description': 'Sort order.'},
                        'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100, 'description': 'Max results.'},
                        'offset': {'type': 'integer', 'minimum': 0, 'description': 'Pagination offset.'},
                    },
                    common,
                ),
                required=('query',),
            ),
            _build_search,
        ),
        (
            'insightpro_entry',
            'Inspect full details and member evidence for an InsightPro insight or problem ID.',
            _obj_schema(
                _merge_props(
                    {
                        'entry_id': {'type': 'string', 'minLength': 1, 'description': 'InsightPro entry ID.'},
                        'members': {'type': 'integer', 'minimum': 0, 'maximum': 50, 'description': 'Max member rows.'},
                        'papers': {'type': 'integer', 'minimum': 0, 'maximum': 100, 'description': 'Max paper IDs shown.'},
                    },
                    common,
                ),
                required=('entry_id',),
            ),
            _build_entry,
        ),
        (
            'insightpro_paper',
            'Fetch a source paper record by numeric InsightPro ID or arXiv ID.',
            _obj_schema(
                _merge_props(
                    {
                        'paper_id': {'type': 'string', 'minLength': 1, 'description': 'Numeric paper ID or arXiv ID.'},
                    },
                    common,
                ),
                required=('paper_id',),
            ),
            _build_paper,
        ),
        (
            'insightpro_web_search',
            'Search public scholarly indexes (arXiv, OpenAlex, Crossref, DataCite). Logs snapshot when task_dir is set.',
            _obj_schema(
                _merge_props(
                    {
                        'query': {'type': 'string', 'minLength': 1, 'description': 'Scholarly search query.'},
                        'source': {
                            'type': 'string',
                            'enum': ['arxiv', 'openalex', 'crossref', 'datacite'],
                            'description': 'Upstream scholarly source (default: arxiv).',
                        },
                        'sort': {'type': 'string', 'enum': ['relevance', 'date'], 'description': 'Sort order.'},
                        'limit': {'type': 'integer', 'minimum': 1, 'maximum': 50, 'description': 'Max results.'},
                    },
                    common,
                ),
                required=('query',),
            ),
            _build_web_search,
        ),
        (
            'insightpro_web_citing',
            'Find forward-citing papers for a DOI, arXiv ID, or OpenAlex ID.',
            _obj_schema(
                _merge_props(
                    {
                        'ref': {'type': 'string', 'minLength': 1, 'description': 'Paper identifier (DOI, arXiv ID, or OpenAlex ID).'},
                        'limit': {'type': 'integer', 'minimum': 1, 'maximum': 50, 'description': 'Max citing works.'},
                    },
                    common,
                ),
                required=('ref',),
            ),
            _build_web_citing,
        ),
        (
            'insightpro_web_fetch',
            'Fetch bounded HTML/PDF text from a URL with SHA-256 evidence caching.',
            _obj_schema(
                _merge_props(
                    {
                        'url': {'type': 'string', 'minLength': 1, 'description': 'Target http(s) URL (e.g. arXiv abs/pdf page).'},
                        'start': {'type': 'integer', 'minimum': 0, 'description': 'Character offset.'},
                        'chars': {'type': 'integer', 'minimum': 1, 'maximum': 100000, 'description': 'Max chars to return.'},
                        'find': {'type': 'string', 'description': 'Optional substring to center the excerpt around.'},
                    },
                    common,
                ),
                required=('url',),
            ),
            _build_web_fetch,
        ),
        (
            'insightpro_task_status',
            'Inspect existing InsightPro task workspaces, evidence counts, ideas, reviews, and latest validation.',
            _obj_schema(common),
            _build_task_status,
        ),
        (
            'insightpro_init_task',
            'Initialize a structured InsightPro task workspace (defaults harness to "infinity").',
            _obj_schema(
                _merge_props(
                    {
                        'question': {'type': 'string', 'minLength': 1, 'description': 'Research question.'},
                        'scope': {'type': 'string', 'description': 'Constraints or scope notes.'},
                        'mode': {'type': 'string', 'enum': ['strict_single', 'native_research'], 'description': 'Task mode.'},
                        'knowledge_mode': {'type': 'string', 'enum': ['api', 'full'], 'description': 'Knowledge mode.'},
                        'domain': {'type': 'string', 'description': 'Primary InsightPro domain ID.'},
                        'cross_domain': {
                            'type': 'array',
                            'items': {'type': 'string', 'minLength': 1},
                            'description': 'Additional cross-domain IDs.',
                        },
                        'harness': {'type': 'string', 'description': 'Harness label (default: infinity).'},
                        'model': {'type': 'string', 'description': 'Model label.'},
                    },
                    common,
                ),
                required=('question',),
            ),
            _build_init_task,
        ),
        (
            'insightpro_worker_brief',
            'Generate a self-contained handoff prompt for a native Infinity Code child thread (spawn_thread).',
            _obj_schema(
                _merge_props(
                    {
                        'role': {
                            'type': 'string',
                            'enum': ['explore', 'critique', 'revise', 'select', 'blueprint', 'custom'],
                            'description': 'Worker role.',
                        },
                        'focus': {'type': 'string', 'description': 'Specific focus or topic slice.'},
                        'assignment': {'type': 'string', 'description': 'Concrete worker assignment.'},
                        'expected_return': {'type': 'string', 'description': 'Expected deliverable format.'},
                        'access': {
                            'type': 'string',
                            'enum': ['shared-write', 'return-only'],
                            'description': 'Whether worker writes directly to task_dir or returns payloads.',
                        },
                        'override_strict_single': {'type': 'boolean', 'description': 'Override strict_single guard.'},
                    },
                    common,
                ),
                required=('actor',),
            ),
            _build_worker_brief,
        ),
        (
            'insightpro_register_evidence',
            'Record external or local note evidence into the task ledger.',
            _obj_schema(
                _merge_props(
                    {
                        'source_type': {
                            'type': 'string',
                            'enum': ['insightpro_api', 'web', 'arxiv', 'paper', 'local_note'],
                            'description': 'Evidence source type.',
                        },
                        'title': {'type': 'string', 'minLength': 1, 'description': 'Evidence title.'},
                        'url': {'type': 'string', 'description': 'Source URL.'},
                        'content': {'type': 'string', 'description': 'Inline text/JSON content.'},
                        'content_file': {'type': 'string', 'description': 'Path to content file.'},
                        'verification_level': {
                            'type': 'string',
                            'enum': ['captured', 'cited_only', 'unverifiable'],
                            'description': 'Verification level.',
                        },
                        'metadata': {'type': 'object', 'description': 'Optional JSON metadata object.'},
                    },
                    common,
                ),
                required=('source_type', 'title'),
            ),
            _build_register_evidence,
        ),
        (
            'insightpro_save_idea',
            'Save a versioned Idea Card JSON object via stdin and run validation.',
            _obj_schema(
                _merge_props(
                    {
                        'idea': {'type': 'object', 'description': 'Idea Card JSON payload.'},
                        'idea_id': {'type': 'string', 'description': 'Target idea ID for versioning.'},
                        'parent_version': {'type': 'integer', 'minimum': 1, 'description': 'Parent idea version.'},
                        'require_web_crosscheck': {'type': 'boolean', 'description': 'Require web novelty cross-check.'},
                        'allow_missing_entry_ids': {'type': 'boolean', 'description': 'Allow missing InsightPro IDs.'},
                        'min_fetched_works': {'type': 'integer', 'minimum': 0, 'description': 'Minimum fetched prior works.'},
                    },
                    common,
                ),
                required=('idea',),
            ),
            _build_save_idea,
        ),
        (
            'insightpro_save_review',
            'Validate and save a critique, revision_response, or selection review JSON object.',
            _obj_schema(
                _merge_props(
                    {
                        'review': {'type': 'object', 'description': 'Review JSON payload.'},
                        'review_id': {'type': 'string', 'description': 'Optional review ID.'},
                        'require_web_crosscheck': {'type': 'boolean', 'description': 'Require web novelty cross-check.'},
                        'allow_missing_entry_ids': {'type': 'boolean', 'description': 'Allow missing InsightPro IDs.'},
                        'min_fetched_works': {'type': 'integer', 'minimum': 0, 'description': 'Minimum fetched prior works.'},
                        'strict_collaboration': {'type': 'boolean', 'description': 'Enforce strict collaboration checks.'},
                    },
                    common,
                ),
                required=('review',),
            ),
            _build_save_review,
        ),
        (
            'insightpro_save_blueprint',
            'Save a versioned Research Blueprint bound to a frozen validated Idea Card.',
            _obj_schema(
                _merge_props(
                    {
                        'blueprint': {'type': 'object', 'description': 'Blueprint JSON payload.'},
                        'blueprint_id': {'type': 'string', 'description': 'Optional blueprint ID.'},
                        'source_idea_id': {'type': 'string', 'description': 'Frozen source idea ID.'},
                        'source_version': {'type': 'integer', 'minimum': 1, 'description': 'Frozen source idea version.'},
                        'parent_version': {'type': 'integer', 'minimum': 1, 'description': 'Parent blueprint version.'},
                    },
                    common,
                ),
                required=('blueprint',),
            ),
            _build_save_blueprint,
        ),
        (
            'insightpro_validate',
            'Run 3-layer deterministic verification on a task, idea, review, blueprint, or file.',
            _obj_schema(
                _merge_props(
                    {
                        'idea_id': {'type': 'string', 'minLength': 1, 'description': 'Idea ID to validate.'},
                        'blueprint_id': {'type': 'string', 'minLength': 1, 'description': 'Blueprint ID to validate.'},
                        'review_id': {'type': 'string', 'minLength': 1, 'description': 'Review ID to validate.'},
                        'file': {'type': 'string', 'minLength': 1, 'description': 'Path to idea/blueprint JSON file.'},
                        'version': {'type': 'integer', 'minimum': 1, 'description': 'Specific idea/blueprint version.'},
                        'kind': {'type': 'string', 'enum': ['auto', 'idea', 'blueprint'], 'description': 'Kind for file validation.'},
                        'require_web_crosscheck': {'type': 'boolean', 'description': 'Require web novelty cross-check.'},
                        'allow_missing_entry_ids': {'type': 'boolean', 'description': 'Allow missing InsightPro IDs.'},
                        'min_fetched_works': {'type': 'integer', 'minimum': 0, 'description': 'Minimum fetched prior works.'},
                        'strict_collaboration': {'type': 'boolean', 'description': 'Enforce strict collaboration invariants.'},
                    },
                    common,
                )
            ),
            _build_validate,
        ),
        (
            'insightpro_export',
            'Merge actor evidence shards and render IDEAS.json, IDEA.md, SEARCH_LOG.md, and SUMMARY.md.',
            _obj_schema(
                _merge_props(
                    {
                        'idea_id': {
                            'type': 'array',
                            'items': {'type': 'string', 'minLength': 1},
                            'description': 'Optional subset of idea IDs to export.',
                        },
                    },
                    common,
                )
            ),
            _build_export,
        ),
        (
            'insightpro_read_task_artifact',
            'Read an authentic InsightPro task artifact (task.json or files under ideas/, reviews/, blueprints/, validation/, outputs/, or evidence/shards/) safely across sandboxed child threads.',
            _obj_schema(
                {
                    'task_dir': {'type': 'string', 'minLength': 1, 'description': 'Absolute path to an InsightPro task directory containing task.json.'},
                    'relative_path': {'type': 'string', 'minLength': 1, 'description': 'Relative path inside task_dir (e.g. ideas/idea-001/v001.json or reviews/rev-1.json).'},
                    'max_chars': {'type': 'integer', 'minimum': 1, 'maximum': MAX_ARTIFACT_CHARS, 'description': 'Maximum characters returned (default 32000).'},
                },
                required=('task_dir', 'relative_path'),
            ),
            None,
        ),
    ]
    out = {}
    for name, desc, schema, builder in specs:
        entry = {'name': name, 'description': desc, 'inputSchema': schema, 'builder': builder}
        if name == 'insightpro_read_task_artifact':
            entry['handler'] = _handle_read_task_artifact
        out[name] = entry
    return out


TOOLS = _build_tool_specs()


def _matches_type(val, expected):
    if expected == 'string':
        return isinstance(val, str)
    if expected == 'integer':
        return isinstance(val, int) and not isinstance(val, bool)
    if expected == 'number':
        return isinstance(val, (int, float)) and not isinstance(val, bool)
    if expected == 'boolean':
        return isinstance(val, bool)
    if expected == 'array':
        return isinstance(val, list)
    if expected == 'object':
        return isinstance(val, dict)
    return True


def _validate_value(val, schema, path):
    expected_type = schema.get('type')
    if expected_type and not _matches_type(val, expected_type):
        raise ValueError(f'{path} must be of type {expected_type}')
    if 'enum' in schema and val not in schema['enum']:
        raise ValueError(f'{path} must be one of {schema["enum"]}')
    if isinstance(val, str):
        min_len = schema.get('minLength')
        if min_len is not None and len(val.strip()) < min_len:
            raise ValueError(f'{path} must not be empty')
    if isinstance(val, int) and not isinstance(val, bool):
        if 'minimum' in schema and val < schema['minimum']:
            raise ValueError(f'{path} must be >= {schema["minimum"]}')
        if 'maximum' in schema and val > schema['maximum']:
            raise ValueError(f'{path} must be <= {schema["maximum"]}')
    if isinstance(val, dict):
        props = schema.get('properties') or {}
        for req_key in schema.get('required') or ():
            if req_key not in val or val[req_key] is None:
                raise ValueError(f'Missing required argument: {req_key}')
        if schema.get('additionalProperties') is False:
            extra = sorted(k for k in val.keys() if k not in props)
            if extra:
                raise ValueError(f'Unexpected argument(s) for {path}: {", ".join(extra)}')
        for key, item_val in val.items():
            if key in props:
                _validate_value(item_val, props[key], f'{path}.{key}')
    elif isinstance(val, list) and 'items' in schema:
        for idx, elem in enumerate(val):
            _validate_value(elem, schema['items'], f'{path}[{idx}]')


def _run_cli(tool_name, args):
    spec = TOOLS.get(tool_name)
    if spec is None:
        return None, (JSONRPC_INVALID_PARAMS, f'Unknown tool: {tool_name}')
    if args is None:
        args = {}
    if not isinstance(args, dict):
        return None, (JSONRPC_INVALID_PARAMS, 'Tool arguments must be a JSON object')
    try:
        _validate_value(args, spec['inputSchema'], tool_name)
        handler = spec.get('handler')
        if handler is not None:
            return handler(args)
        sub_argv, stdin_payload = spec['builder'](args)
    except ValueError as exc:
        return None, (JSONRPC_INVALID_PARAMS, str(exc))

    if not CLI_PATH.is_file():
        return (
            {
                'content': [{'type': 'text', 'text': f'InsightPro CLI not found at {CLI_PATH}'}],
                'isError': True,
            },
            None,
        )

    common_argv = []
    _append_common_flags(common_argv, args)
    argv = [sys.executable, str(CLI_PATH), sub_argv[0], *common_argv, *sub_argv[1:]]

    req_timeout = args.get('timeout')
    if isinstance(req_timeout, int) and not isinstance(req_timeout, bool):
        sub_timeout = max(30, min(req_timeout + 20, MAX_SUBPROCESS_TIMEOUT))
    else:
        sub_timeout = DEFAULT_SUBPROCESS_TIMEOUT

    try:
        proc = subprocess.run(
            argv,
            input=stdin_payload,
            text=True,
            capture_output=True,
            timeout=sub_timeout,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return (
            {
                'content': [{'type': 'text', 'text': f'Tool {tool_name} timed out after {sub_timeout}s'}],
                'isError': True,
            },
            None,
        )
    except OSError as exc:
        return (
            {
                'content': [{'type': 'text', 'text': f'Failed to execute InsightPro CLI: {exc}'}],
                'isError': True,
            },
            None,
        )

    stdout = (proc.stdout or '').strip()
    stderr = (proc.stderr or '').strip()
    parts = [p for p in (stdout, stderr) if p]
    text = '\n\n'.join(parts) if parts else f'(exit code {proc.returncode})'
    return (
        {
            'content': [{'type': 'text', 'text': text}],
            'isError': proc.returncode != 0,
        },
        None,
    )


def _send_json(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, separators=(',', ':')) + '\n')
    sys.stdout.flush()


def _reply_result(req_id, result):
    _send_json({'jsonrpc': '2.0', 'id': req_id, 'result': result})


def _reply_error(req_id, code, message):
    _send_json({'jsonrpc': '2.0', 'id': req_id, 'error': {'code': code, 'message': message}})


def _handle_request(msg, server_version):
    if not isinstance(msg, dict):
        _reply_error(None, JSONRPC_INVALID_REQUEST, 'JSON-RPC message must be an object')
        return
    if msg.get('jsonrpc') != '2.0':
        _reply_error(msg.get('id'), JSONRPC_INVALID_REQUEST, 'jsonrpc must be "2.0"')
        return

    has_id = 'id' in msg
    req_id = msg.get('id')
    method = msg.get('method')
    if not isinstance(method, str) or not method:
        if has_id:
            _reply_error(req_id, JSONRPC_INVALID_REQUEST, 'method must be a non-empty string')
        return

    # Notifications carry no id and expect no response.
    if not has_id:
        return

    params = msg.get('params')
    if params is not None and not isinstance(params, dict):
        _reply_error(req_id, JSONRPC_INVALID_PARAMS, 'params must be an object')
        return
    params = params or {}

    if method == 'initialize':
        requested = params.get('protocolVersion')
        proto = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
        _reply_result(
            req_id,
            {
                'protocolVersion': proto,
                'capabilities': {'tools': {}},
                'serverInfo': {'name': 'insightpro', 'version': server_version},
            },
        )
        return

    if method == 'ping':
        _reply_result(req_id, {})
        return

    if method == 'tools/list':
        tools_list = [
            {
                'name': spec['name'],
                'description': spec['description'],
                'inputSchema': spec['inputSchema'],
            }
            for spec in TOOLS.values()
        ]
        _reply_result(req_id, {'tools': tools_list})
        return

    if method == 'tools/call':
        tool_name = params.get('name')
        if not isinstance(tool_name, str) or not tool_name.strip():
            _reply_error(req_id, JSONRPC_INVALID_PARAMS, 'tools/call requires non-empty string "name"')
            return
        result, err = _run_cli(tool_name, params.get('arguments'))
        if err is not None:
            _reply_error(req_id, err[0], err[1])
        else:
            _reply_result(req_id, result)
        return

    _reply_error(req_id, JSONRPC_METHOD_NOT_FOUND, f'Method not found: {method}')


def main():
    server_version = _load_server_version()
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError as exc:
            _reply_error(None, JSONRPC_PARSE_ERROR, f'Parse error: {exc}')
            continue
        try:
            _handle_request(msg, server_version)
        except Exception as exc:  # pragma: no cover - defensive boundary
            sys.stderr.write(f'insightpro mcp_server internal error: {exc}\n')
            sys.stderr.flush()
            if isinstance(msg, dict) and 'id' in msg:
                _reply_error(msg.get('id'), JSONRPC_INTERNAL_ERROR, str(exc))
    return 0


if __name__ == '__main__':
    sys.exit(main())
