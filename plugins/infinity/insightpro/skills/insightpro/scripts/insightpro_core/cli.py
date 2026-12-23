"""Unified command-line interface for InsightPro Core (stdlib only)."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys

from . import CORE_VERSION, PUBLIC_API, SCHEMA_VERSION
from .artifacts.store import ACCESS_MODES, KNOWLEDGE_MODES, TASK_MODES, WORKER_ROLES, TaskStore
from .evidence.ledger import EvidenceLedger, expected_origins_for_task, extract_verified_evidence
from .kb.pipeline import kb_build, kb_ingest_batch, kb_init, kb_prepare_batch, kb_status
from .kb.server import create_kb_server
from .kb.store import LocalKBStore, inspect_kb
from .knowledge.backend import resolve_backend
from .knowledge.client import (
    APIError,
    InsightProClient,
    fmt_domain_overview,
    fmt_domains_search,
    fmt_entry,
    fmt_paper,
    page_note,
)
from .knowledge.web import citing_papers, fetch_url, search_web
from .utils import atomic_write_json, atomic_write_text, read_json
from .validation.validator import (
    compute_collaboration_coverage,
    submit_blueprint,
    submit_review,
    validate_blueprint,
    validate_idea,
    validate_review,
    validate_task,
)


def _resolve_task_dir(args):
    if getattr(args, 'task_dir', None):
        return Path(args.task_dir).resolve()
    if getattr(args, 'task_id', None):
        return TaskStore(getattr(args, 'tasks_root', None)).task_dir(args.task_id)
    if getattr(args, 'no_log', False):
        return None
    env_dir = os.environ.get('INSIGHTPRO_TASK_DIR')
    if env_dir:
        return Path(env_dir).resolve()
    return None


def _make_ledger_and_client(args):
    tdir = _resolve_task_dir(args)
    actor = getattr(args, 'actor', None) or 'main'
    base = getattr(args, 'base', None)
    no_log = bool(getattr(args, 'no_log', False))
    ledger = None
    task_meta = None
    if tdir is not None:
        task_meta = TaskStore(getattr(args, 'tasks_root', None)).load_task(tdir)
        ledger = EvidenceLedger.for_task(
            tdir,
            actor=actor,
            base_url=base,
            enabled=False if no_log else None,
        )
    effective_base = base or (ledger.base_url if ledger else None)
    client = resolve_backend(
        kb_path=getattr(args, 'kb', None),
        federate=bool(getattr(args, 'federate', False)),
        base_url=effective_base,
        lang=args.lang,
        timeout=args.timeout,
        ledger=ledger,
        task_meta=task_meta,
    )
    return tdir, ledger, client


def _cmd_stats(args):
    _, _, client = _make_ledger_and_client(args)
    r = client.stats()
    if args.json:
        return r
    d = r['data']
    by = d.get('by_kind') or {}
    return (
        f'InsightPro at {client.base}: {d.get("domains")} domains, {by.get("insight")} insights, '
        f'{by.get("problem")} problems, {d.get("papers")} papers ({d.get("source_cards")} structured cards)'
    )


def _cmd_domains(args):
    _, _, client = _make_ledger_and_client(args)
    r = client.domains_search(' '.join(args.query), limit=args.limit, evidence=args.evidence)
    if args.json:
        return r
    txt = fmt_domains_search(r, args.width)
    if r.get('remote_warning'):
        txt += f'\n[remote_warning] {r["remote_warning"]}'
    return txt


def _cmd_names(args):
    _, _, client = _make_ledger_and_client(args)
    r = client.domains_list(q=' '.join(args.query) if args.query else None, limit=args.limit, offset=args.offset)
    if args.json:
        return r
    out = []
    for d in r.get('data') or []:
        c = d.get('counts') or {}
        name = d.get('name_en') or d.get('name') or d['id']
        out.append(f'{d["id"]} — {name}  ({c.get("insights", 0)} insights · {c.get("problems", 0)} problems)')
    if not out:
        out.append('No domain name matches. Try: domains "<question in plain words>".')
    note = page_note(r.get('page'), 'domains')
    return '\n'.join(out + ([note] if note else []))


def _cmd_domain(args):
    _, _, client = _make_ledger_and_client(args)
    r = client.domain_overview(args.id, limit=args.limit)
    return r if args.json else fmt_domain_overview(r, args.width)


def _cmd_entries(args):
    _, _, client = _make_ledger_and_client(args)
    r = client.domain_entries(
        args.id,
        args.kind,
        q=args.q,
        sort=args.sort,
        mode=args.mode,
        limit=args.limit,
        offset=args.offset,
        after=args.after,
    )
    if args.json:
        return r
    out = [fmt_entry(e, args.width) for e in r.get('data') or []] or [f'No {args.kind}s returned.']
    note = page_note(r.get('page'), args.kind + 's')
    return '\n'.join(out + ([note] if note else []))


def _cmd_semantic(args):
    _, _, client = _make_ledger_and_client(args)
    r = client.semantic_search(
        ' '.join(args.query),
        kind=args.kind,
        domain=args.domain,
        limit=args.limit,
        sort=args.sort,
    )
    if args.json:
        return r
    txt = '\n'.join(fmt_entry(e, args.width) for e in r.get('data') or []) or 'No entries returned.'
    if r.get('remote_warning'):
        txt += f'\n[remote_warning] {r["remote_warning"]}'
    return txt


def _cmd_search(args):
    _, _, client = _make_ledger_and_client(args)
    r = client.lexical_search(
        ' '.join(args.query),
        kind=args.kind,
        domain=args.domain,
        mode=args.mode,
        fields=args.fields,
        limit=args.limit,
        offset=args.offset,
        sort=args.sort,
    )
    if args.json:
        return r
    out = [fmt_entry(e, args.width) for e in r.get('data') or []]
    if not out:
        out.append('No lexical match. Try: semantic "<description>" or --mode any.')
    note = page_note(r.get('page'))
    if note:
        out.append(note)
    if r.get('remote_warning'):
        out.append(f'[remote_warning] {r["remote_warning"]}')
    return '\n'.join(out)


def _cmd_entry(args):
    _, _, client = _make_ledger_and_client(args)
    r = client.entry(args.id)
    if args.json:
        return r
    from .knowledge.client import clip

    e = r['data']
    out = [fmt_entry(e, 0)]
    if e.get('first_seen'):
        out.append(f'   first seen: paper {e["first_seen"].get("paper")} ({e["first_seen"].get("year")})')
    for pair in (e.get('conditional_pairs') or [])[:3]:
        out.append(
            f'   condition: {clip(pair.get("a"), args.width)} / {clip(pair.get("b"), args.width)} — '
            f'{clip(pair.get("why"), args.width)}'
        )
    papers = e.get('supporting_papers') or []
    out.append(
        f'   supporting papers ({len(papers)}): {", ".join(map(str, papers[: args.papers]))}'
        + (' …' if len(papers) > args.papers else '')
    )
    members = e.get('members') or []
    if members:
        out.append(f'\nMember evidence ({len(members)} total, showing {min(args.members, len(members))}):')
        for m in members[: args.members]:
            out.append(f'  - {m.get("id")}: {clip(m.get("statement"), args.width)}')
            for key in ('works_when', 'fails_when'):
                if m.get(key):
                    out.append(f'      {key.replace("_", " ")}: {clip(m[key], args.width)}')
            if m.get('supporting_papers'):
                out.append(f'      papers: {", ".join(map(str, m["supporting_papers"][:6]))}')
    out.append('Read a paper with: paper <id>   (several: papers <id> <id> ...)')
    return '\n'.join(out)


def _cmd_paper(args):
    _, _, client = _make_ledger_and_client(args)
    res, papers = client.paper(args.id)
    if args.json:
        return res
    if not papers:
        return f'No InsightPro paper matched {args.id} (the library covers only part of the literature).'
    return '\n\n'.join(fmt_paper(p, p.get('_origin_uri') or client.base, args.width) for p in papers)


def _cmd_papers(args):
    _, _, client = _make_ledger_and_client(args)
    r = client.papers_batch(args.ids)
    if args.json:
        return r
    data = r['data']
    out = [fmt_paper(p, p.get('_origin_uri') or client.base, args.width) for p in data.get('papers') or []]
    if data.get('missing_ids'):
        out.append(f'missing ids: {", ".join(map(str, data["missing_ids"]))}')
    if data.get('unavailable_ids'):
        out.append(f'unavailable remote ids: {", ".join(map(str, data["unavailable_ids"]))}')
    if r.get('remote_warning'):
        out.append(f'[remote_warning] {r["remote_warning"]}')
    return '\n\n'.join(out)


def _cmd_domain_context(args):
    tdir, ledger, client = _make_ledger_and_client(args)
    if tdir is not None and not args.output_dir and (ledger is None or not ledger.enabled):
        raise ValueError(
            'Task evidence logging is disabled (--no-log); pass an explicit --output-dir to export full domain context outside evidence/.'
        )
    out_dir = Path(args.output_dir) if args.output_dir else (tdir / 'evidence' if tdir else None)
    if out_dir is None:
        raise ValueError('Provide --output-dir or --task-dir / --task-id for domain-context')
    rows, manifest = client.domain_context(args.id)
    raw = ''.join(json.dumps(row, ensure_ascii=False, separators=(',', ':')) + '\n' for row in rows)
    manifest.update(
        chars=len(raw),
        sha256=hashlib.sha256(raw.encode('utf-8')).hexdigest(),
        context_file='full_domain_context.jsonl',
    )
    if ledger and ledger.enabled and not args.output_dir:
        res = ledger.write_full_context(args.id, raw, manifest)
        return {
            'ok': True,
            'data': manifest,
            'output_dir': str(out_dir),
            'persisted': res['persisted'],
            'evidence': res['evidence'],
        }
    out_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_text(out_dir / 'full_domain_context.jsonl', raw)
    atomic_write_json(out_dir / 'full_domain_manifest.json', manifest)
    return {'ok': True, 'data': manifest, 'output_dir': str(out_dir)}


def _cmd_web_search(args):
    tdir, ledger, _ = _make_ledger_and_client(args)
    return search_web(
        args.query,
        source=args.source,
        limit=args.limit,
        sort=args.sort,
        ledger=ledger,
        task_dir=tdir,
        timeout=args.timeout,
    )


def _cmd_web_citing(args):
    _, ledger, _ = _make_ledger_and_client(args)
    return citing_papers(args.ref, limit=args.limit, ledger=ledger, timeout=args.timeout)


def _cmd_web_fetch(args):
    tdir, ledger, _ = _make_ledger_and_client(args)
    return fetch_url(
        args.url,
        start=args.start,
        chars=args.chars,
        find=args.find,
        ledger=ledger,
        task_dir=tdir,
        timeout=args.timeout,
        persist_cache=False if getattr(args, 'no_log', False) else None,
    )


def _cmd_init_task(args):
    store = TaskStore(getattr(args, 'tasks_root', None))
    raw_kb = getattr(args, 'kb', None) or os.environ.get('INSIGHTPRO_KB_PATH')
    federate = bool(getattr(args, 'federate', False) or os.environ.get('INSIGHTPRO_KB_FEDERATE') == '1')
    kb_path = None
    kb_origin = None
    if raw_kb:
        kb_store = LocalKBStore(raw_kb)
        kb_path = str(kb_store.kb_dir)
        kb_origin = kb_store.origin_uri
    elif federate:
        raise ValueError('--federate requires --kb <path>')
    tdir, meta = store.init_task(
        question=args.question,
        scope=args.scope,
        mode=args.mode,
        knowledge_mode=args.knowledge_mode,
        primary_domain=args.domain,
        cross_domains=args.cross_domain,
        task_id=args.task_id,
        harness=args.harness,
        model=args.model,
        api_base_url=args.base or os.environ.get('INSIGHTPRO_API_BASE_URL') or PUBLIC_API,
        kb_path=kb_path,
        kb_origin=kb_origin,
        federate=federate,
        logging_enabled=not args.no_log,
    )
    return {'ok': True, 'task_id': meta['task_id'], 'task_dir': str(tdir), 'task': meta}


def _cmd_task_status(args):
    tdir = _resolve_task_dir(args)
    store = TaskStore(getattr(args, 'tasks_root', None))
    if tdir is None:
        return {'ok': True, 'tasks_root': str(store.tasks_root), 'tasks': store.list_tasks()}
    meta = store.load_task(tdir)
    ev = extract_verified_evidence(
        tpath := tdir,
        expected_base_url=meta.get('api_base_url'),
        allowed_origins=expected_origins_for_task(meta),
    )
    raw_ideas = store.list_ideas(tpath)
    raw_ownership = store.list_idea_ownership(tpath)
    raw_reviews = store.list_reviews(tpath)
    ideas = [
        {
            'idea_id': c['idea_id'],
            'version': c.get('version'),
            'verification_status': c.get('verification_status'),
            'title': c.get('title'),
        }
        for c in raw_ideas
    ]
    reviews = [
        {'review_id': r['review_id'], 'seq': r.get('seq'), 'kind': r.get('kind'), 'actor': r.get('actor')}
        for r in raw_reviews
    ]
    blueprints = [
        {
            'blueprint_id': b['blueprint_id'],
            'version': b.get('version'),
            'source_idea_id': b.get('source_idea_id'),
            'source_version': b.get('source_version'),
            'core_mechanism_status': b.get('core_mechanism_status'),
            'verification_status': b.get('verification_status'),
            'title': b.get('title'),
        }
        for b in store.list_blueprints(tpath)
    ]
    val_latest = read_json(tpath / 'validation' / 'latest.json', default=None)
    cov = compute_collaboration_coverage(tpath, store=store, ideas=raw_ideas, ownership=raw_ownership, reviews=raw_reviews)
    return {
        'ok': True,
        'task': meta,
        'task_dir': str(tpath),
        'evidence_stats': ev['stats'],
        'integrity_errors': ev['integrity_errors'],
        'ideas': ideas,
        'reviews': reviews,
        'blueprints': blueprints,
        'collaboration_coverage': cov,
        'latest_validation': val_latest,
    }


def _cmd_register_evidence(args):
    tdir = _resolve_task_dir(args)
    if tdir is None:
        raise ValueError('register-evidence requires --task-dir or --task-id')
    if args.source_type == 'full_context':
        raise ValueError('Manual register-evidence cannot mint full_context receipts; use domain-context instead')
    if args.url and str(args.url).strip().lower().startswith('kb://'):
        raise ValueError('Manual register-evidence cannot forge kb:// URIs; use kb-fetch with --kb')
    ledger = EvidenceLedger.for_task(tdir, actor=args.actor, enabled=False if args.no_log else None)
    raw_content = Path(args.content_file).read_text(encoding='utf-8') if args.content_file else args.content
    content = raw_content
    if isinstance(raw_content, str) and raw_content.lstrip().startswith('{'):
        try:
            parsed = json.loads(raw_content)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            content = parsed
    meta = json.loads(args.metadata) if args.metadata else {}
    rec = ledger.register_evidence(
        source_type=args.source_type,
        title=args.title,
        url=args.url,
        content=content,
        verification_level=args.verification_level,
        metadata=meta,
    )
    return {'ok': True, 'evidence': rec}


def _cmd_save_idea(args):
    tdir = _resolve_task_dir(args)
    if tdir is None:
        raise ValueError('save-idea requires --task-dir or --task-id')
    if args.min_fetched_works < 0:
        raise ValueError('--min-fetched-works must be >= 0')
    payload = json.loads(Path(args.file).read_text(encoding='utf-8') if args.file != '-' else sys.stdin.read())
    store = TaskStore(getattr(args, 'tasks_root', None))
    ver_path, saved = store.save_idea(
        tdir,
        payload,
        idea_id=args.idea_id,
        actor=args.actor,
        parent_version=args.parent_version,
    )
    report = validate_idea(
        tdir,
        saved['idea_id'],
        version=saved['version'],
        require_web_crosscheck=args.require_web_crosscheck,
        require_insightpro_evidence=not args.allow_missing_entry_ids,
        min_fetched_works=args.min_fetched_works,
    )
    store.save_validation_report(tpath := tdir, report, expected_generation=report.get('evidence_generation'))
    return {
        'ok': report['ok'],
        'saved': True,
        'idea_id': saved['idea_id'],
        'version': saved['version'],
        'path': str(ver_path),
        'task_dir': str(tpath),
        'validation': report,
    }


def _cmd_save_review(args):
    tdir = _resolve_task_dir(args)
    if tdir is None:
        raise ValueError('save-review requires --task-dir or --task-id')
    if args.min_fetched_works < 0:
        raise ValueError('--min-fetched-works must be >= 0')
    payload = json.loads(Path(args.file).read_text(encoding='utf-8') if args.file != '-' else sys.stdin.read())
    explicit_actor = getattr(args, '_explicit_actor', None)
    rev_path, saved, report = submit_review(
        tdir,
        payload,
        review_id=args.review_id,
        actor=explicit_actor,
        require_web_crosscheck=args.require_web_crosscheck,
        require_insightpro_evidence=not args.allow_missing_entry_ids,
        min_fetched_works=args.min_fetched_works,
        strict_collaboration=args.strict_collaboration,
    )
    return {
        'ok': report['ok'],
        'saved': rev_path is not None,
        'review_id': saved.get('review_id'),
        'path': str(rev_path) if rev_path else None,
        'validation': report,
    }


def _cmd_save_blueprint(args):
    tdir = _resolve_task_dir(args)
    if tdir is None:
        raise ValueError('save-blueprint requires --task-dir or --task-id')
    payload = json.loads(Path(args.file).read_text(encoding='utf-8') if args.file != '-' else sys.stdin.read())
    ver_path, saved, report = submit_blueprint(
        tdir,
        payload,
        blueprint_id=args.blueprint_id,
        source_idea_id=args.source_idea_id,
        source_version=args.source_version,
        actor=args.actor,
        parent_version=args.parent_version,
    )
    return {
        'ok': report['ok'],
        'saved': ver_path is not None,
        'blueprint_id': saved.get('blueprint_id'),
        'version': saved.get('version'),
        'source_idea_id': saved.get('source_idea_id'),
        'source_version': saved.get('source_version'),
        'path': str(ver_path) if ver_path else None,
        'task_dir': str(tdir),
        'validation': report,
    }


def _cmd_validate(args):
    if args.min_fetched_works < 0:
        raise ValueError('--min-fetched-works must be >= 0')
    if args.version is not None and not (args.idea_id or args.blueprint_id):
        raise ValueError('--version requires --idea-id or --blueprint-id')
    if getattr(args, 'kind', 'auto') != 'auto' and not args.file:
        raise ValueError('--kind requires --file')
    if getattr(args, 'strict_collaboration', False) and (
        args.file is not None or args.idea_id is not None or args.blueprint_id is not None
    ):
        raise ValueError('--strict-collaboration applies to Review or Task validation, not single Idea or Blueprint targets')
    for empty_flag, label in (
        (args.file, '--file'),
        (args.idea_id, '--idea-id'),
        (args.blueprint_id, '--blueprint-id'),
        (args.review_id, '--review-id'),
    ):
        if empty_flag is not None and not str(empty_flag).strip():
            raise ValueError(f'{label} cannot be empty')

    tdir = _resolve_task_dir(args)
    store = TaskStore(getattr(args, 'tasks_root', None))
    if args.file:
        payload = json.loads(Path(args.file).read_text(encoding='utf-8'))
        req_kind = getattr(args, 'kind', 'auto')
        if req_kind == 'auto':
            is_bp = isinstance(payload, dict) and 'source_idea_id' in payload and 'sections' in payload
            req_kind = 'blueprint' if is_bp else 'idea'
        if req_kind == 'blueprint':
            if args.require_web_crosscheck or args.allow_missing_entry_ids or args.min_fetched_works > 0:
                raise ValueError(
                    '--require-web-crosscheck, --allow-missing-entry-ids, and --min-fetched-works apply to Idea/Task/Review validation, not Blueprint targets'
                )
            report = validate_blueprint(tdir, payload, update_store_status=False)
        else:
            report = validate_idea(
                tdir,
                payload,
                require_web_crosscheck=args.require_web_crosscheck,
                require_insightpro_evidence=not args.allow_missing_entry_ids,
                min_fetched_works=args.min_fetched_works,
                update_store_status=False,
            )
    elif args.blueprint_id:
        if tdir is None:
            raise ValueError('Validating a blueprint_id requires --task-dir or --task-id')
        if args.require_web_crosscheck or args.allow_missing_entry_ids or args.min_fetched_works > 0:
            raise ValueError(
                '--require-web-crosscheck, --allow-missing-entry-ids, and --min-fetched-works apply to Idea/Task/Review validation, not Blueprint targets'
            )
        report = validate_blueprint(tdir, args.blueprint_id, version=args.version)
    elif args.review_id:
        if tdir is None:
            raise ValueError('Validating a review requires --task-dir or --task-id')
        report = validate_review(
            tdir,
            args.review_id,
            require_web_crosscheck=args.require_web_crosscheck,
            require_insightpro_evidence=not args.allow_missing_entry_ids,
            min_fetched_works=args.min_fetched_works,
            strict_collaboration=args.strict_collaboration,
        )
    elif args.idea_id:
        if tdir is None:
            raise ValueError('Validating an idea_id requires --task-dir or --task-id')
        report = validate_idea(
            tdir,
            args.idea_id,
            version=args.version,
            require_web_crosscheck=args.require_web_crosscheck,
            require_insightpro_evidence=not args.allow_missing_entry_ids,
            min_fetched_works=args.min_fetched_works,
        )
    else:
        if tdir is None:
            raise ValueError('validate requires --task-dir, --task-id, or --file')
        report = validate_task(
            tdir,
            require_web_crosscheck=args.require_web_crosscheck,
            require_insightpro_evidence=not args.allow_missing_entry_ids,
            min_fetched_works=args.min_fetched_works,
            strict_collaboration=args.strict_collaboration,
        )
    if tdir is not None and (tdir / 'task.json').is_file():
        store.save_validation_report(tdir, report, expected_generation=report.get('evidence_generation'))
    return report


def _cmd_export(args):
    tdir = _resolve_task_dir(args)
    if tdir is None:
        raise ValueError('export requires --task-dir or --task-id')
    store = TaskStore(getattr(args, 'tasks_root', None))
    return {'ok': True, **store.export_outputs(tdir, idea_ids=args.idea_id)}


def _cmd_clean_task(args):
    tdir = _resolve_task_dir(args)
    if tdir is None:
        raise ValueError('clean-task requires --task-dir or --task-id')
    store = TaskStore(getattr(args, 'tasks_root', None))
    return {'ok': True, **store.clean_task(tdir, evidence_only=args.evidence_only)}


def _cmd_worker_brief(args):
    tdir = _resolve_task_dir(args)
    if tdir is None:
        raise ValueError('worker-brief requires --task-dir or --task-id')
    store = TaskStore(getattr(args, 'tasks_root', None))
    core_parent = Path(__file__).resolve().parents[1]
    cli_path = core_parent / 'insightpro_cli.py'
    if (core_parent.parent / 'references').is_dir():
        refs_dir = core_parent.parent / 'references'
    else:
        refs_dir = core_parent / 'skills' / 'insightpro' / 'references'
    res = store.build_worker_brief(
        tdir,
        actor=args.actor,
        role=args.role,
        focus=args.focus,
        assignment=args.assignment,
        expected_return=args.expected_return,
        access_mode=args.access,
        allow_strict_single_override=args.override_strict_single,
        cli_path=cli_path,
        references_dir=refs_dir,
    )
    return res if args.json else res['brief']


def _cmd_kb_fetch(args):
    _, _, backend = _make_ledger_and_client(args)
    if not hasattr(backend, 'fetch_paper_text'):
        raise ValueError('kb-fetch requires --kb <path> or a task initialized with --kb')
    return backend.fetch_paper_text(args.key, start=args.start, chars=args.chars, find=args.find)


def _cmd_kb_init(args):
    return kb_init(
        args.kb_dir,
        domain_id=args.domain,
        name=args.name,
        description=args.description,
        kb_id=args.kb_id,
    )


def _cmd_kb_build(args):
    return kb_build(
        args.kb_dir,
        inputs=args.input,
        domain_id=args.domain,
        name=args.name,
        description=args.description,
        add=args.add,
        mode=args.mode,
        llm_provider=args.llm_provider or os.environ.get('INSIGHTPRO_LLM_PROVIDER') or 'openai-responses',
        llm_base_url=args.llm_base_url or os.environ.get('INSIGHTPRO_LLM_BASE_URL'),
        llm_model=args.llm_model or os.environ.get('INSIGHTPRO_LLM_MODEL'),
        llm_reduce_model=args.llm_reduce_model or os.environ.get('INSIGHTPRO_LLM_REDUCE_MODEL'),
        llm_api_key_env=args.llm_api_key_env or os.environ.get('INSIGHTPRO_LLM_API_KEY_ENV'),
        llm_workers=args.llm_workers,
        cpu_workers=args.cpu_workers,
        embed=args.embed,
        embed_model=args.embed_model,
        timeout=args.timeout,
    )


def _cmd_kb_prepare_batch(args):
    return kb_prepare_batch(
        args.kb_dir,
        inputs=args.input,
        stage=args.stage,
        shard_size=args.shard_size,
        add=args.add,
        domain_id=args.domain,
        name=args.name,
        description=args.description,
        cpu_workers=args.cpu_workers,
    )


def _cmd_kb_ingest_batch(args):
    return kb_ingest_batch(args.kb_dir, files=args.file, model_label=args.model_label)


def _cmd_kb_status(args):
    return kb_status(args.kb_dir)


def _cmd_kb_inspect(args):
    return inspect_kb(args.kb_dir, check=args.check, show_papers=args.papers, show_entries=args.entries)


def _cmd_kb_serve(args):
    backend = resolve_backend(
        kb_path=args.kb_dir,
        federate=args.federate,
        base_url=getattr(args, 'base', None),
        lang=args.lang,
        timeout=args.timeout,
    )
    srv = create_kb_server(backend, host=args.host, port=args.port)
    actual_port = srv.server_address[1]
    print(
        json.dumps(
            {
                'ok': True,
                'listening': f'http://{args.host}:{actual_port}',
                'origin_uri': backend.origin_uri,
                'federated': bool(args.federate),
            }
        ),
        flush=True,
    )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.shutdown()
        srv.server_close()
    return {'ok': True, 'stopped': True}


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--base', default=argparse.SUPPRESS, help='InsightPro API root URL')
    common.add_argument('--kb', default=argparse.SUPPRESS, help='local InsightPro KB directory or kb.sqlite path')
    common.add_argument('--federate', action='store_true', default=argparse.SUPPRESS, help='combine --kb with remote InsightPro API')
    common.add_argument('--lang', choices=['en', 'zh'], default=argparse.SUPPRESS, help='response language (en|zh)')
    common.add_argument('--json', action='store_true', default=argparse.SUPPRESS, help='print raw JSON output')
    common.add_argument('--width', type=int, default=argparse.SUPPRESS, help='max chars per text field (0 = unlimited)')
    common.add_argument('--timeout', type=int, default=argparse.SUPPRESS, help='HTTP timeout seconds (60)')
    common.add_argument('--task-dir', default=argparse.SUPPRESS, help='task directory for evidence ledger')
    common.add_argument('--task-id', default=argparse.SUPPRESS, help='task ID resolved inside --tasks-root')
    common.add_argument('--tasks-root', default=argparse.SUPPRESS, help='root directory for tasks (.insightpro/tasks)')
    common.add_argument('--actor', default=argparse.SUPPRESS, help='actor/agent shard identifier (default: main)')
    common.add_argument('--no-log', action='store_true', default=argparse.SUPPRESS, help='disable evidence disk logging')

    p = argparse.ArgumentParser(
        prog='insightpro_cli.py',
        description=f'InsightPro Core CLI v{CORE_VERSION} (schema {SCHEMA_VERSION})',
        parents=[common],
    )
    sub = p.add_subparsers(dest='cmd', required=True)

    s = sub.add_parser('stats', parents=[common], help='InsightPro library counts')
    s.set_defaults(func=_cmd_stats)

    s = sub.add_parser('domains', parents=[common], help='rank research domains semantically')
    s.add_argument('query', nargs='+')
    s.add_argument('--limit', type=int, default=8)
    s.add_argument('--evidence', type=int, default=3)
    s.set_defaults(func=_cmd_domains)

    s = sub.add_parser('names', parents=[common], help='find domains by name or id keywords')
    s.add_argument('query', nargs='*')
    s.add_argument('--limit', type=int, default=20)
    s.add_argument('--offset', type=int, default=0)
    s.set_defaults(func=_cmd_names)

    s = sub.add_parser('domain', parents=[common], help='domain overview with top insights and problems')
    s.add_argument('id')
    s.add_argument('--limit', type=int, default=8)
    s.set_defaults(func=_cmd_domain)

    s = sub.add_parser('entries', parents=[common], help='list domain insights, problems, or papers')
    s.add_argument('id')
    s.add_argument('--kind', choices=['insight', 'problem', 'paper'], required=True)
    s.add_argument('--sort', choices=['id', 'relevance', 'paper_count'], default=None)
    s.add_argument('--q', default=None)
    s.add_argument('--mode', choices=['all', 'any'], default='all')
    s.add_argument('--limit', type=int, default=20)
    s.add_argument('--offset', type=int, default=None)
    s.add_argument('--after', default=None)
    s.set_defaults(func=_cmd_entries)

    s = sub.add_parser('semantic', parents=[common], help='semantic search within or across domains')
    s.add_argument('query', nargs='+')
    s.add_argument('--kind', choices=['insight', 'problem'])
    s.add_argument('--domain')
    s.add_argument('--sort', choices=['relevance', 'paper_count'], default='relevance')
    s.add_argument('--limit', type=int, default=10)
    s.set_defaults(func=_cmd_semantic)

    s = sub.add_parser('search', parents=[common], help='lexical BM25 search')
    s.add_argument('query', nargs='+')
    s.add_argument('--kind', choices=['insight', 'problem'])
    s.add_argument('--domain')
    s.add_argument('--mode', choices=['all', 'any'], default='all')
    s.add_argument('--fields', default=None)
    s.add_argument('--sort', choices=['id', 'relevance', 'paper_count'])
    s.add_argument('--limit', type=int, default=10)
    s.add_argument('--offset', type=int, default=0)
    s.set_defaults(func=_cmd_search)

    s = sub.add_parser('entry', parents=[common], help='full entry details with member evidence')
    s.add_argument('id')
    s.add_argument('--members', type=int, default=5)
    s.add_argument('--papers', type=int, default=20)
    s.set_defaults(func=_cmd_entry)

    s = sub.add_parser('paper', parents=[common], help='paper record by numeric ID or arXiv ID')
    s.add_argument('id')
    s.set_defaults(func=_cmd_paper)

    s = sub.add_parser('papers', parents=[common], help='batch lookup up to 50 numeric paper IDs')
    s.add_argument('ids', nargs='+')
    s.set_defaults(func=_cmd_papers)

    s = sub.add_parser('domain-context', parents=[common], help='complete paginated domain context export')
    s.add_argument('id')
    s.add_argument('--output-dir', default=None)
    s.set_defaults(func=_cmd_domain_context)

    s = sub.add_parser('web-search', parents=[common], help='public scholarly search (arXiv, OpenAlex, Crossref, DataCite)')
    s.add_argument('query')
    s.add_argument('--source', choices=['arxiv', 'openalex', 'crossref', 'datacite'], default='arxiv')
    s.add_argument('--sort', choices=['relevance', 'date'], default='relevance')
    s.add_argument('--limit', type=int, default=8)
    s.set_defaults(func=_cmd_web_search)

    s = sub.add_parser('web-citing', parents=[common], help='forward citation search (OpenAlex / Semantic Scholar)')
    s.add_argument('ref')
    s.add_argument('--limit', type=int, default=12)
    s.set_defaults(func=_cmd_web_citing)

    s = sub.add_parser('web-fetch', parents=[common], help='bounded HTML/PDF source reader with SHA-256 cache')
    s.add_argument('url')
    s.add_argument('--start', type=int, default=0)
    s.add_argument('--chars', type=int, default=18000)
    s.add_argument('--find', default=None)
    s.set_defaults(func=_cmd_web_fetch)

    s = sub.add_parser('kb-fetch', parents=[common], help='bounded local KB paper text reader with SHA-256 ledger capture')
    s.add_argument('key', help='local paper_id, arXiv ID, or kb:// paper URI')
    s.add_argument('--start', type=int, default=0)
    s.add_argument('--chars', type=int, default=18000)
    s.add_argument('--find', default=None)
    s.set_defaults(func=_cmd_kb_fetch)

    kb_parser = sub.add_parser('kb', parents=[common], help='build, inspect, and serve local InsightPro knowledge bases')
    kb_sub = kb_parser.add_subparsers(dest='kb_cmd', required=True)

    ks = kb_sub.add_parser('init', parents=[common], help='initialize a new local KB directory')
    ks.add_argument('kb_dir')
    ks.add_argument('--domain', required=True, help='domain slug matching ^[a-z0-9][a-z0-9-]{0,47}$')
    ks.add_argument('--name', default=None)
    ks.add_argument('--description', default='')
    ks.add_argument('--kb-id', default=None)
    ks.set_defaults(func=_cmd_kb_init)

    ks = kb_sub.add_parser('build', parents=[common], help='ingest PDF/TeX papers and distill a local KB')
    ks.add_argument('kb_dir')
    ks.add_argument('--input', action='append', required=True, help='paper file, directory, or archive (repeatable)')
    ks.add_argument('--domain', default=None)
    ks.add_argument('--name', default=None)
    ks.add_argument('--description', default='')
    ks.add_argument('--add', action='store_true', help='incrementally add new papers to an existing KB')
    ks.add_argument('--mode', choices=['llm', 'heuristic'], default='llm')
    ks.add_argument('--llm-provider', choices=['openai-responses', 'openai-chat', 'anthropic'], default=None)
    ks.add_argument('--llm-base-url', default=None)
    ks.add_argument('--llm-model', default=None)
    ks.add_argument('--llm-reduce-model', default=None)
    ks.add_argument('--llm-api-key-env', default=None)
    ks.add_argument('--llm-workers', type=int, default=16)
    ks.add_argument('--cpu-workers', type=int, default=None)
    ks.add_argument('--embed', action='store_true')
    ks.add_argument('--embed-model', default='text-embedding-3-small')
    ks.set_defaults(func=_cmd_kb_build)

    ks = kb_sub.add_parser('prepare-batch', parents=[common], help='prepare host-agent batch shards (no separate API key needed)')
    ks.add_argument('kb_dir')
    ks.add_argument('--input', action='append', default=None)
    ks.add_argument('--stage', choices=['auto', 'map', 'reduce'], default='auto')
    ks.add_argument('--shard-size', type=int, default=5)
    ks.add_argument('--add', action='store_true')
    ks.add_argument('--domain', default=None)
    ks.add_argument('--name', default=None)
    ks.add_argument('--description', default='')
    ks.add_argument('--cpu-workers', type=int, default=None)
    ks.set_defaults(func=_cmd_kb_prepare_batch)

    ks = kb_sub.add_parser('ingest-batch', parents=[common], help='validate host-agent batch outputs and compile kb.sqlite')
    ks.add_argument('kb_dir')
    ks.add_argument('--file', action='append', default=None)
    ks.add_argument('--model-label', default='host-batch')
    ks.set_defaults(func=_cmd_kb_ingest_batch)

    ks = kb_sub.add_parser('status', parents=[common], help='inspect local KB build checkpoints and counts')
    ks.add_argument('kb_dir')
    ks.set_defaults(func=_cmd_kb_status)

    ks = kb_sub.add_parser('inspect', parents=[common], help='verify local KB schema, FTS, and cursor invariants')
    ks.add_argument('kb_dir')
    ks.add_argument('--check', action='store_true')
    ks.add_argument('--papers', action='store_true')
    ks.add_argument('--entries', action='store_true')
    ks.set_defaults(func=_cmd_kb_inspect)

    ks = kb_sub.add_parser('serve', parents=[common], help='run read-only localhost /api/v1/* server for a local KB')
    ks.add_argument('kb_dir')
    ks.add_argument('--host', default='127.0.0.1')
    ks.add_argument('--port', type=int, default=8765)
    ks.set_defaults(func=_cmd_kb_serve)

    s = sub.add_parser('init-task', parents=[common], help='initialize a task workspace')
    s.add_argument('--question', required=True)
    s.add_argument('--scope', default='')
    s.add_argument('--mode', choices=list(TASK_MODES), default='native_research')
    s.add_argument('--knowledge-mode', choices=list(KNOWLEDGE_MODES), default='api')
    s.add_argument('--domain', default=None)
    s.add_argument('--cross-domain', action='append', default=[])
    s.add_argument('--harness', default=None)
    s.add_argument('--model', default=None)
    s.set_defaults(func=_cmd_init_task)

    s = sub.add_parser('task-status', parents=[common], help='inspect task status, evidence counts, and artifacts')
    s.set_defaults(func=_cmd_task_status)

    s = sub.add_parser('register-evidence', parents=[common], help='record external or local evidence')
    s.add_argument('--source-type', choices=['insightpro_api', 'web', 'arxiv', 'paper', 'local_note', 'full_context'], required=True)
    s.add_argument('--title', required=True)
    s.add_argument('--url', default=None)
    s.add_argument('--content', default=None)
    s.add_argument('--content-file', default=None)
    s.add_argument('--verification-level', choices=['captured', 'cited_only', 'unverifiable'], default=None)
    s.add_argument('--metadata', default=None)
    s.set_defaults(func=_cmd_register_evidence)

    s = sub.add_parser('save-idea', parents=[common], help='save versioned Idea Card and run validation')
    s.add_argument('--file', required=True, help='JSON path or "-" for stdin')
    s.add_argument('--idea-id', default=None)
    s.add_argument('--parent-version', type=int, default=None)
    s.add_argument('--require-web-crosscheck', action='store_true')
    s.add_argument('--allow-missing-entry-ids', action='store_true')
    s.add_argument('--min-fetched-works', type=int, default=0)
    s.set_defaults(func=_cmd_save_idea)

    s = sub.add_parser('save-review', parents=[common], help='validate and save critique, revision_response, or selection')
    s.add_argument('--file', required=True, help='JSON path or "-" for stdin')
    s.add_argument('--review-id', default=None)
    s.add_argument('--require-web-crosscheck', action='store_true')
    s.add_argument('--allow-missing-entry-ids', action='store_true')
    s.add_argument('--min-fetched-works', type=int, default=0)
    s.add_argument('--strict-collaboration', action='store_true')
    s.set_defaults(func=_cmd_save_review)

    s = sub.add_parser('save-blueprint', parents=[common], help='save versioned Research Blueprint bound to a frozen Idea Card and validate')
    s.add_argument('--file', required=True, help='JSON path or "-" for stdin')
    s.add_argument('--blueprint-id', default=None)
    s.add_argument('--source-idea-id', default=None)
    s.add_argument('--source-version', type=int, default=None)
    s.add_argument('--parent-version', type=int, default=None)
    s.set_defaults(func=_cmd_save_blueprint)

    s = sub.add_parser('validate', parents=[common], help='run 3-layer deterministic verification')
    val_targets = s.add_mutually_exclusive_group()
    val_targets.add_argument('--idea-id', default=None)
    val_targets.add_argument('--blueprint-id', default=None)
    val_targets.add_argument('--review-id', default=None)
    val_targets.add_argument('--file', default=None)
    s.add_argument('--version', type=int, default=None)
    s.add_argument('--kind', choices=['auto', 'idea', 'blueprint'], default='auto')
    s.add_argument('--require-web-crosscheck', action='store_true')
    s.add_argument('--allow-missing-entry-ids', action='store_true')
    s.add_argument('--min-fetched-works', type=int, default=0)
    s.add_argument('--strict-collaboration', action='store_true')
    s.set_defaults(func=_cmd_validate)

    s = sub.add_parser('export', parents=[common], help='merge ledger shards and render IDEAS.json/IDEA.md/SEARCH_LOG.md/SUMMARY.md')
    s.add_argument('--idea-id', action='append', default=None)
    s.set_defaults(func=_cmd_export)

    s = sub.add_parser('clean-task', parents=[common], help='clean evidence records or delete task workspace')
    s.add_argument('--evidence-only', action='store_true')
    s.set_defaults(func=_cmd_clean_task)

    s = sub.add_parser('worker-brief', parents=[common], help='render self-contained handoff prompt for a native subagent/worker')
    s.add_argument('--role', choices=list(WORKER_ROLES), default='explore')
    s.add_argument('--focus', default='')
    s.add_argument('--assignment', default='')
    s.add_argument('--expected-return', default='')
    s.add_argument('--access', choices=list(ACCESS_MODES), default='shared-write')
    s.add_argument('--override-strict-single', action='store_true')
    s.set_defaults(func=_cmd_worker_brief)

    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    args._explicit_actor = getattr(args, 'actor', None)
    defaults = {
        'base': None,
        'kb': None,
        'federate': False,
        'lang': 'en',
        'json': False,
        'width': 320,
        'timeout': 60,
        'task_dir': None,
        'task_id': None,
        'tasks_root': None,
        'actor': 'main',
        'no_log': False,
    }
    for k, v in defaults.items():
        if not hasattr(args, k):
            setattr(args, k, v)

    try:
        result = args.func(args)
    except APIError as exc:
        print(f'InsightPro API error: {exc}', file=sys.stderr)
        if exc.transient:
            print('The service may be temporarily unavailable; record and report honestly rather than guessing.', file=sys.stderr)
        else:
            print('Check the id or arguments; find valid ids with: domains / names / semantic / search.', file=sys.stderr)
        return 2
    except (ValueError, FileNotFoundError, FileExistsError, LookupError, RuntimeError) as exc:
        print(f'insightpro_cli: {exc}', file=sys.stderr)
        return 2

    if isinstance(result, (dict, list)):
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if args.cmd in ('validate', 'save-idea', 'save-review', 'save-blueprint') and result.get('ok') is False:
            return 1
        return 0

    print(result)
    return 0


if __name__ == '__main__':
    sys.exit(main())
