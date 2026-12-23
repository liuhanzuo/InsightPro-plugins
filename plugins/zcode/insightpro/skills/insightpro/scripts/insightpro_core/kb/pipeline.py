"""End-to-end 4-stage local KB build pipeline, incremental delta updates, and provider-free batch state machine."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path

from .. import CORE_VERSION, SCHEMA_VERSION
from ..schema import load_schema, validate_schema
from ..utils import atomic_write_json, ensure_within, locked_file, read_json, redact_value, sha256_bytes, utc_now
from . import (
    KB_API_VERSION,
    KB_DOMAIN_ID_RE,
    KB_FORMAT,
    make_kb_uid,
    normalize_domain_id,
    resolve_kb_paths,
)
from .cluster import match_delta_cards, precluster_items
from .ingest import discover_inputs, ingest_inputs
from .llm import (
    CARD_SYSTEM_PROMPT,
    SYNTHESIS_SYSTEM_PROMPT,
    StdlibLLMClient,
    build_paper_card_prompt,
    build_synthesis_cluster_prompt,
    heuristic_extract_paper_card,
    heuristic_synthesize_cluster,
)
from .store import LocalKBStore, compile_kb_sqlite

PROMPT_VERSION = 'v1'


def _empty_manifest(*, kb_id, kb_uid, domain_id, domain_name, description=''):
    now = utc_now()
    return {
        'kb_format': KB_FORMAT,
        'kb_id': kb_id,
        'kb_uid': kb_uid,
        'origin_uri': f'kb://{kb_uid}',
        'api_version': KB_API_VERSION,
        'core_version': CORE_VERSION,
        'schema_version': SCHEMA_VERSION,
        'sqlite_path': 'kb.sqlite',
        'domains': [
            {
                'id': domain_id,
                'name': domain_name,
                'name_en': domain_name,
                'name_zh': None,
                'description': description,
                'description_en': description,
                'description_zh': None,
            }
        ],
        'counts': {
            'domains': 1,
            'papers': 0,
            'source_cards': 0,
            'insights': 0,
            'problems': 0,
            'entries': 0,
        },
        'next_seq': {},
        'embedding_model': None,
        'embedding_dim': None,
        'created_at': now,
        'updated_at': now,
    }


def kb_init(kb_dir, *, domain_id, name=None, description='', kb_id=None):
    """Initialize a new local Knowledge Base directory with `kb.json` and empty `kb.sqlite`."""
    kb_root, sqlite_path, manifest_path = resolve_kb_paths(kb_dir)
    clean_domain = str(domain_id or '').strip().lower()
    if not KB_DOMAIN_ID_RE.fullmatch(clean_domain):
        suggested = normalize_domain_id(clean_domain)
        raise ValueError(
            f'Invalid domain id {domain_id!r}; must match {KB_DOMAIN_ID_RE.pattern} (try {suggested!r})'
        )
    if manifest_path.exists() or sqlite_path.exists():
        raise FileExistsError(f'Local KB already initialized at {kb_root}')

    kb_root.mkdir(parents=True, exist_ok=True)
    ensure_within(kb_root, kb_root, check_symlinks=True)
    for sub in ('build/sources', 'build/cards', 'build/synthesis', 'build/batches', 'build/errors'):
        ensure_within(kb_root / sub, kb_root, check_symlinks=True).mkdir(parents=True, exist_ok=True)

    clean_kb_id = str(kb_id or clean_domain).strip()
    kb_uid = make_kb_uid(clean_kb_id)
    dom_name = str(name or clean_domain.replace('-', ' ').title()).strip()
    manifest = _empty_manifest(
        kb_id=clean_kb_id,
        kb_uid=kb_uid,
        domain_id=clean_domain,
        domain_name=dom_name,
        description=str(description or '').strip(),
    )
    compiled = compile_kb_sqlite(
        kb_root,
        manifest=manifest,
        domains=manifest['domains'],
        papers=[],
        entries=[],
    )
    return {'ok': True, 'kb_dir': str(kb_root), 'manifest': compiled}


def _ensure_kb_initialized(kb_dir, *, domain_id=None, name=None, description=''):
    kb_root, _, manifest_path = resolve_kb_paths(kb_dir)
    if manifest_path.is_file():
        manifest = read_json(manifest_path)
        if not isinstance(manifest, dict) or not manifest.get('kb_uid'):
            raise ValueError(f'Corrupt kb.json in {kb_root}')
        for sub in ('build/sources', 'build/cards', 'build/synthesis', 'build/batches', 'build/errors'):
            ensure_within(kb_root / sub, kb_root, check_symlinks=True).mkdir(parents=True, exist_ok=True)
        return kb_root, manifest
    clean_dom = normalize_domain_id(domain_id or kb_root.name or 'local-domain')
    res = kb_init(kb_root, domain_id=clean_dom, name=name, description=description)
    return kb_root, res['manifest']


def _cards_dir(kb_root):
    return ensure_within(kb_root / 'build' / 'cards', kb_root)


def _load_cached_card(kb_root, source_sha256, *, mode='llm', model=None):
    path = ensure_within(_cards_dir(kb_root) / f'{source_sha256}.json', kb_root)
    if not path.is_file():
        return None
    rec = read_json(path, default=None)
    if not isinstance(rec, dict) or not isinstance(rec.get('card'), dict):
        return None
    rec_mode = rec.get('mode')
    if rec.get('prompt_version') and rec['prompt_version'] != PROMPT_VERSION:
        return None
    if mode != 'heuristic' and rec_mode == 'heuristic':
        return None
    if mode == 'llm' and rec_mode == 'llm' and model and rec.get('model') and rec.get('model') != model:
        return None
    if validate_schema(rec['card'], 'kb_paper_card'):
        return None
    return rec['card']


def _save_cached_card(kb_root, paper, card, *, mode, model=None):
    issues = validate_schema(card, 'kb_paper_card')
    if issues:
        raise ValueError(f'Invalid paper card for paper_id={paper["paper_id"]}: {issues[0]}')
    clean_card = redact_value(card)
    payload = {
        'paper_id': paper['paper_id'],
        'source_sha256': paper['source_sha256'],
        'prompt_version': PROMPT_VERSION,
        'mode': mode,
        'model': model,
        'saved_at': utc_now(),
        'card': clean_card,
    }
    path = ensure_within(_cards_dir(kb_root) / f'{paper["source_sha256"]}.json', kb_root)
    atomic_write_json(path, payload)
    return clean_card


def _synthesis_dir(kb_root, domain_id):
    return ensure_within(kb_root / 'build' / 'synthesis' / domain_id, kb_root)


def _cluster_cache_id(kind, items, existing_entry=None):
    """Compute a stable content-addressed cluster cache identifier independent of list ordering."""
    sig = [
        kind,
        existing_entry['id'] if isinstance(existing_entry, dict) and existing_entry.get('id') else '',
        sorted([int(it['paper_id']), str(it.get('statement') or '')] for it in items),
    ]
    digest = sha256_bytes(json.dumps(sig, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
    return f'{kind}_{digest[:12]}'


def _load_cached_synthesis(kb_root, domain_id, cid, *, mode='llm', model=None):
    path = ensure_within(_synthesis_dir(kb_root, domain_id) / f'{cid}.json', kb_root)
    if not path.is_file():
        return None
    rec = read_json(path, default=None)
    if not isinstance(rec, dict):
        return None
    if isinstance(rec.get('synthesis'), dict):
        rec_mode = rec.get('mode')
        if rec.get('prompt_version') and rec['prompt_version'] != PROMPT_VERSION:
            return None
        if mode != 'heuristic' and rec_mode == 'heuristic':
            return None
        if mode == 'llm' and rec_mode == 'llm' and model and rec.get('model') and rec.get('model') != model:
            return None
        synth = rec['synthesis']
    elif isinstance(rec.get('families'), list):
        synth = rec
    else:
        return None
    if validate_schema(synth, 'kb_synthesis_cluster'):
        return None
    return synth


def _save_cached_synthesis(kb_root, domain_id, cid, synth, *, kind, mode, model=None):
    issues = validate_schema(synth, 'kb_synthesis_cluster')
    if issues:
        raise ValueError(f'Invalid cluster synthesis for {cid}: {issues[0]}')
    clean_synth = redact_value(synth)
    payload = {
        'cluster_id': cid,
        'kind': kind,
        'prompt_version': PROMPT_VERSION,
        'mode': mode,
        'model': model,
        'saved_at': utc_now(),
        'synthesis': clean_synth,
    }
    synth_dir = _synthesis_dir(kb_root, domain_id)
    synth_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(ensure_within(synth_dir / f'{cid}.json', kb_root), payload)
    return clean_synth


def _unlink_globs(directory, patterns):
    if not directory.is_dir():
        return
    for pat in patterns:
        for p in sorted(directory.glob(pat)):
            if p.is_file() or p.is_symlink():
                p.unlink()


def _papers_to_cluster_items(papers):
    """Extract normalized problem and insight items from papers with attached cards."""
    problems = []
    insights = []
    for p in papers:
        card = p.get('card') or {}
        pid = int(p['paper_id'])
        dom_id = (p.get('domains') or [p.get('domain')])[0]
        base = {
            'paper_id': pid,
            'domain_id': dom_id,
            'year': p.get('year'),
            'title': p.get('title'),
            'reading_basis': p.get('reading_basis', 'pdf_fulltext'),
            'research_object': card.get('research_object') or '',
            'technique_name': (card.get('technique') or {}).get('name') if isinstance(card.get('technique'), dict) else None,
            'cited_identifiers': p.get('cited_identifiers') or [],
        }
        prob = card.get('problem') or {}
        if isinstance(prob, dict) and str(prob.get('statement') or '').strip():
            problems.append(
                {
                    **base,
                    'statement': prob['statement'].strip(),
                    'mechanism': (prob.get('why_hard') or '').strip() or None,
                    'scope': (prob.get('scope') or '').strip() or None,
                    'works_when': None,
                    'fails_when': None,
                }
            )
        ins = card.get('insight') or {}
        if isinstance(ins, dict) and str(ins.get('statement') or '').strip():
            insights.append(
                {
                    **base,
                    'statement': ins['statement'].strip(),
                    'mechanism': (ins.get('mechanism') or '').strip() or None,
                    'scope': (prob.get('scope') if isinstance(prob, dict) else '') or None,
                    'works_when': (ins.get('works_when') or '').strip() or None,
                    'fails_when': (ins.get('fails_when') or '').strip() or None,
                }
            )
    return problems, insights


def _build_member_row(item):
    pid = int(item['paper_id'])
    techs = [{'name': item['technique_name'], 'papers': [pid]}] if item.get('technique_name') else []
    return {
        'id': f'm{pid}',
        'statement': item['statement'],
        'mechanism': item.get('mechanism'),
        'supporting_papers': [pid],
        'techniques': techs,
        'scope_tag': item.get('research_object') or '',
        'works_when': item.get('works_when'),
        'fails_when': item.get('fails_when'),
        'source': item.get('reading_basis', 'pdf_fulltext'),
    }


def _compute_first_seen(supporting_pids, paper_map):
    best = None
    for pid in supporting_pids:
        p = paper_map.get(int(pid)) or {}
        yr = p.get('year')
        key = (0 if yr is not None else 1, int(yr) if yr is not None else 9999, int(pid))
        if best is None or key < best[0]:
            best = (key, {'paper': int(pid), 'year': yr})
    return best[1] if best else None


def _merge_techniques(raw_techs, cluster_items, valid_pids_set):
    by_name = {}
    for t in raw_techs or []:
        if not isinstance(t, dict) or not str(t.get('name') or '').strip():
            continue
        name = str(t['name']).strip()
        pids = {int(x) for x in (t.get('papers') or []) if int(x) in valid_pids_set}
        if pids:
            by_name.setdefault(name, set()).update(pids)
    for it in cluster_items:
        pid = int(it['paper_id'])
        tname = str(it.get('technique_name') or '').strip()
        if pid in valid_pids_set and tname:
            by_name.setdefault(tname, set()).add(pid)
    return [{'name': name, 'papers': sorted(pids)} for name, pids in sorted(by_name.items())]


def _materialize_entries_from_clusters(
    *,
    domain_id,
    domain_name,
    kind,
    cluster_outputs,
    paper_map,
    next_seq,
    existing_entries_by_id=None,
):
    """Deterministically assign entry IDs, counts, tiers, members, and provenance from synthesized clusters."""
    existing_map = dict(existing_entries_by_id or {})
    seq_key = f'{domain_id}:{kind}'
    cur_seq = int(next_seq.get(seq_key, 1))
    tag = 'I' if kind == 'insight' else 'P'
    new_or_updated = {}

    for cluster_items, synth_res in cluster_outputs:
        item_by_pid = {int(it['paper_id']): it for it in cluster_items}
        cluster_pids = set(item_by_pid.keys())
        families = synth_res.get('families') or []
        for fam in families:
            raw_pids = [int(x) for x in (fam.get('member_paper_ids') or []) if int(x) in cluster_pids]
            if not raw_pids:
                raw_pids = sorted(cluster_pids)
            ex_id = fam.get('existing_entry_id')
            if isinstance(ex_id, str) and ex_id in existing_map:
                old_entry = existing_map[ex_id]
                merged_sup = sorted(set(int(x) for x in (old_entry.get('supporting_papers') or [])) | set(raw_pids))
                old_members = {m.get('id'): m for m in (old_entry.get('members') or []) if isinstance(m, dict) and m.get('id')}
                for pid in raw_pids:
                    if pid in item_by_pid:
                        mrow = _build_member_row(item_by_pid[pid])
                        old_members[mrow['id']] = mrow
                members = [old_members[k] for k in sorted(old_members)]
                old_techs = old_entry.get('techniques') or []
                techs = _merge_techniques(
                    list(old_techs) + list(fam.get('techniques') or []),
                    [item_by_pid[p] for p in raw_pids if p in item_by_pid],
                    set(merged_sup),
                )
                eid = ex_id
            else:
                merged_sup = sorted(set(raw_pids))
                members = [_build_member_row(item_by_pid[pid]) for pid in merged_sup if pid in item_by_pid]
                techs = _merge_techniques(
                    fam.get('techniques') or [],
                    [item_by_pid[p] for p in merged_sup if p in item_by_pid],
                    set(merged_sup),
                )
                eid = f'{domain_id}-{tag}{cur_seq:04d}'
                while eid in existing_map or eid in new_or_updated:
                    cur_seq += 1
                    eid = f'{domain_id}-{tag}{cur_seq:04d}'
                cur_seq += 1

            new_or_updated[eid] = {
                'id': eid,
                'kind': kind,
                'unit': domain_id,
                'unit_name': domain_name,
                'tier': 'domain' if len(merged_sup) >= 2 else 'tail',
                'statement': str(fam.get('statement') or '').strip(),
                'mechanism': str(fam.get('mechanism') or '').strip(),
                'scope': str(fam.get('scope') or '').strip(),
                'conditional_pairs': fam.get('conditional_pairs') or [],
                'techniques': techs,
                'supporting_papers': merged_sup,
                'paper_count': len(merged_sup),
                'first_seen': _compute_first_seen(merged_sup, paper_map),
                'members': members,
                'status': 'local',
            }

    next_seq[seq_key] = cur_seq
    merged_all = dict(existing_map)
    merged_all.update(new_or_updated)
    return [merged_all[k] for k in sorted(merged_all)]


def _make_llm_client(kb_root, *, provider='openai-responses', base_url=None, model=None, api_key_env=None, timeout=120):
    return StdlibLLMClient(
        provider=provider,
        base_url=base_url,
        model=model,
        api_key_env=api_key_env,
        timeout=timeout,
        errors_dir=kb_root / 'build' / 'errors',
    )


def _load_existing_state(kb_root, manifest, *, add=False):
    if not add:
        return list(manifest.get('domains') or []), [], [], set(), set()
    store = LocalKBStore(kb_root)
    ex_domains, ex_papers, ex_entries = store.export_existing_rows()
    used_ids = {int(p['paper_id']) for p in ex_papers}
    known_hashes = {p['source_sha256'] for p in ex_papers}
    return ex_domains, ex_papers, ex_entries, used_ids, known_hashes


def _compute_optional_embeddings(client, papers, entries, *, embed_model):
    """Compute optional L2-normalized float32 embeddings for compiled KB entries."""
    if not entries:
        return {}
    texts = [
        f"{e.get('statement', '')}\n{e.get('mechanism', '')}\n{e.get('scope', '')}"[:4000]
        for e in entries
    ]
    out = {}
    batch_sz = 32
    for start in range(0, len(entries), batch_sz):
        chunk_entries = entries[start : start + batch_sz]
        chunk_texts = texts[start : start + batch_sz]
        vecs = client.embed_texts(chunk_texts, embed_model=embed_model)
        for e, vec in zip(chunk_entries, vecs):
            out[('entry', e['id'])] = vec
    return out


def kb_build(
    kb_dir,
    *,
    inputs,
    domain_id=None,
    name=None,
    description='',
    add=False,
    mode='llm',
    llm_provider='openai-responses',
    llm_base_url=None,
    llm_model=None,
    llm_reduce_model=None,
    llm_api_key_env=None,
    llm_workers=16,
    cpu_workers=None,
    embed=False,
    embed_model='text-embedding-3-small',
    timeout=120,
):
    """Run the 4-stage parallel local KB distillation pipeline (supports `--add` and heuristic offline mode)."""
    if mode not in ('llm', 'heuristic'):
        raise ValueError(f'Unsupported kb build mode {mode!r}; expected "llm" or "heuristic"')

    kb_root, manifest = _ensure_kb_initialized(kb_dir, domain_id=domain_id, name=name, description=description)
    lock_path = ensure_within(kb_root / 'build' / '.build.lock', kb_root)
    with locked_file(lock_path):
        ex_domains, ex_papers, ex_entries, used_ids, known_hashes = _load_existing_state(kb_root, manifest, add=add)
        primary_dom = ex_domains[0] if ex_domains else manifest['domains'][0]
        eff_dom_id = domain_id or primary_dom['id']
        if not KB_DOMAIN_ID_RE.fullmatch(eff_dom_id):
            raise ValueError(f'Invalid domain_id {eff_dom_id!r}')
        dom_by_id = {d['id']: d for d in ex_domains}
        if eff_dom_id not in dom_by_id:
            dom_by_id[eff_dom_id] = {
                'id': eff_dom_id,
                'name': name or eff_dom_id.replace('-', ' ').title(),
                'name_en': name or eff_dom_id.replace('-', ' ').title(),
                'name_zh': None,
                'description': description or '',
                'description_en': description or '',
                'description_zh': None,
            }

        # Stage 1: Multi-process ingest & pairing
        ingested_papers, parse_errors = ingest_inputs(
            inputs,
            kb_dir=kb_root,
            kb_uid=manifest['kb_uid'],
            domain_id=eff_dom_id,
            workers=cpu_workers,
            existing_used_ids=used_ids if add else None,
        )
        if not add and not ingested_papers:
            err_preview = parse_errors[0]['error'] if parse_errors else 'no supported papers parsed'
            raise ValueError(f'Aborted non-incremental KB rebuild: 0 papers parsed ({err_preview})')
        target_papers = (
            [p for p in ingested_papers if p['source_sha256'] not in known_hashes]
            if add
            else ingested_papers
        )
        for p in target_papers:
            p['domains'] = [eff_dom_id]

        # Stage 2: Full-concurrency Map (with atomic checkpoints -> $0 resume)
        llm_client = (
            _make_llm_client(
                kb_root,
                provider=llm_provider,
                base_url=llm_base_url,
                model=llm_model,
                api_key_env=llm_api_key_env,
                timeout=timeout,
            )
            if mode == 'llm'
            else None
        )

        def _extract_one(paper):
            cached = _load_cached_card(kb_root, paper['source_sha256'], mode=mode, model=llm_model)
            if cached is not None:
                return cached, True
            if mode == 'heuristic':
                card = heuristic_extract_paper_card(paper)
                return _save_cached_card(kb_root, paper, card, mode='heuristic', model='heuristic'), False
            prompt = build_paper_card_prompt(paper)
            card, _ = llm_client.complete_json(
                system_prompt=CARD_SYSTEM_PROMPT,
                user_prompt=prompt,
                schema_name='kb_paper_card',
                model=llm_model,
                item_id=f'card-{paper["paper_id"]}',
            )
            return _save_cached_card(kb_root, paper, card, mode='llm', model=llm_model), False

        cache_hits = 0
        if target_papers:
            if mode == 'heuristic' or len(target_papers) == 1:
                for p in target_papers:
                    card, was_hit = _extract_one(p)
                    p['card'] = card
                    p['source_card_available'] = True
                    cache_hits += int(was_hit)
            else:
                max_w = max(1, min(int(llm_workers or 16), len(target_papers), 64))
                with ThreadPoolExecutor(max_workers=max_w) as pool:
                    fut_map = {pool.submit(_extract_one, p): p for p in target_papers}
                    for fut in as_completed(fut_map):
                        p = fut_map[fut]
                        card, was_hit = fut.result()
                        p['card'] = card
                        p['source_card_available'] = True
                        cache_hits += int(was_hit)

        all_papers = (ex_papers + target_papers) if add else target_papers
        paper_map = {int(p['paper_id']): p for p in all_papers}

        # Stage 3 + Stage 4: Pre-cluster (or incremental delta match) -> Parallel Reduce (with $0 checkpoint resume)
        next_seq = dict(manifest.get('next_seq') or {})
        reduce_model = llm_reduce_model or llm_model
        other_domain_entries = [e for e in ex_entries if e.get('unit') != eff_dom_id] if add else []

        def _run_reduce_jobs(kind, jobs):
            if not jobs:
                return []

            def _one(job):
                c_items, ex_fam = job
                cid = _cluster_cache_id(kind, c_items, existing_entry=ex_fam)
                cached = _load_cached_synthesis(kb_root, eff_dom_id, cid, mode=mode, model=reduce_model)
                if cached is not None:
                    return c_items, cached
                if mode == 'heuristic':
                    res = heuristic_synthesize_cluster(kind, c_items, existing_family=ex_fam)
                    return c_items, _save_cached_synthesis(
                        kb_root, eff_dom_id, cid, res, kind=kind, mode='heuristic', model='heuristic'
                    )
                prompt = build_synthesis_cluster_prompt(kind, c_items, existing_family=ex_fam)
                res, _ = llm_client.complete_json(
                    system_prompt=SYNTHESIS_SYSTEM_PROMPT,
                    user_prompt=prompt,
                    schema_name='kb_synthesis_cluster',
                    model=reduce_model,
                    item_id=f'synth-{kind}-{c_items[0]["paper_id"]}',
                )
                return c_items, _save_cached_synthesis(
                    kb_root, eff_dom_id, cid, res, kind=kind, mode='llm', model=reduce_model
                )

            if mode == 'heuristic' or len(jobs) == 1:
                return [_one(j) for j in jobs]
            max_w = max(1, min(int(llm_workers or 16), len(jobs), 64))
            ordered = [None] * len(jobs)
            with ThreadPoolExecutor(max_workers=max_w) as pool:
                futs = {pool.submit(_one, j): idx for idx, j in enumerate(jobs)}
                for fut in as_completed(futs):
                    ordered[futs[fut]] = fut.result()
            return ordered

        if add:
            new_probs, new_ins = _papers_to_cluster_items(target_papers)
            ex_by_kind = {
                'problem': {e['id']: e for e in ex_entries if e['kind'] == 'problem' and e.get('unit') == eff_dom_id},
                'insight': {e['id']: e for e in ex_entries if e['kind'] == 'insight' and e.get('unit') == eff_dom_id},
            }
            final_entries = list(other_domain_entries)
            for kind, new_items in (('problem', new_probs), ('insight', new_ins)):
                matched, unmatched = match_delta_cards(new_items, list(ex_by_kind[kind].values()))
                jobs = [(batch, ex_entry) for ex_entry, batch in matched]
                for cl in precluster_items(unmatched):
                    jobs.append((cl, None))
                outputs = _run_reduce_jobs(kind, jobs)
                scoped_ex = {jb[1]['id']: jb[1] for jb in jobs if jb[1] is not None}
                final_entries.extend(
                    _materialize_entries_from_clusters(
                        domain_id=eff_dom_id,
                        domain_name=dom_by_id[eff_dom_id]['name'],
                        kind=kind,
                        cluster_outputs=outputs,
                        paper_map=paper_map,
                        next_seq=next_seq,
                        existing_entries_by_id=scoped_ex,
                    )
                )
                # Also carry untouched existing entries in the same domain
                touched_ids = {e['id'] for e in final_entries if e.get('unit') == eff_dom_id and e.get('kind') == kind}
                for ex_eid, ex_e in sorted(ex_by_kind[kind].items()):
                    if ex_eid not in touched_ids:
                        final_entries.append(ex_e)
        else:
            probs, ins = _papers_to_cluster_items(all_papers)
            next_seq[f'{eff_dom_id}:problem'] = 1
            next_seq[f'{eff_dom_id}:insight'] = 1
            final_entries = []
            for kind, items in (('problem', probs), ('insight', ins)):
                clusters = precluster_items(items)
                jobs = [(cl, None) for cl in clusters]
                outputs = _run_reduce_jobs(kind, jobs)
                final_entries.extend(
                    _materialize_entries_from_clusters(
                        domain_id=eff_dom_id,
                        domain_name=dom_by_id[eff_dom_id]['name'],
                        kind=kind,
                        cluster_outputs=outputs,
                        paper_map=paper_map,
                        next_seq=next_seq,
                    )
                )

        vectors = {}
        entry_id_set = {e['id'] for e in final_entries}
        if add:
            old_vecs, old_emb_model, old_emb_dim = LocalKBStore(kb_root).export_existing_vectors()
            for (vk, vid), vec in old_vecs.items():
                if vk != 'entry' or vid in entry_id_set:
                    vectors[(vk, vid)] = vec
            if vectors and old_emb_model and not embed:
                manifest['embedding_model'] = old_emb_model
                manifest['embedding_dim'] = old_emb_dim
        if embed and llm_client is not None:
            new_vecs = _compute_optional_embeddings(llm_client, all_papers, final_entries, embed_model=embed_model)
            vectors.update(new_vecs)
        if vectors:
            first_vec = next(iter(vectors.values()))
            manifest['embedding_model'] = embed_model if (embed and llm_client is not None) else manifest.get('embedding_model')
            manifest['embedding_dim'] = len(first_vec)
        else:
            manifest['embedding_model'] = None
            manifest['embedding_dim'] = None

        manifest['next_seq'] = next_seq
        compiled_manifest = compile_kb_sqlite(
            kb_root,
            manifest=manifest,
            domains=[dom_by_id[k] for k in sorted(dom_by_id)],
            papers=all_papers,
            entries=final_entries,
            vectors=vectors,
        )
        return {
            'ok': True,
            'kb_dir': str(kb_root),
            'add': bool(add),
            'mode': mode,
            'ingested_papers': len(target_papers),
            'total_papers': len(all_papers),
            'card_cache_hits': cache_hits,
            'parse_errors': parse_errors,
            'manifest': compiled_manifest,
        }


# ---------- Provider-Free Host-Agent Batch Mode ----------


def kb_prepare_batch(
    kb_dir,
    *,
    inputs=None,
    stage='auto',
    shard_size=5,
    add=False,
    domain_id=None,
    name=None,
    description='',
    cpu_workers=None,
):
    """Prepare self-contained Map or Reduce batch shards under `build/batches/` for active host subagents."""
    kb_root, manifest = _ensure_kb_initialized(kb_dir, domain_id=domain_id, name=name, description=description)
    lock_path = ensure_within(kb_root / 'build' / '.build.lock', kb_root)
    shard_size = max(1, min(20, int(shard_size or 5)))

    with locked_file(lock_path):
        ex_domains, ex_papers, ex_entries, used_ids, known_hashes = _load_existing_state(kb_root, manifest, add=add)
        primary_dom = ex_domains[0] if ex_domains else manifest['domains'][0]
        eff_dom_id = domain_id or primary_dom['id']
        if not KB_DOMAIN_ID_RE.fullmatch(eff_dom_id):
            raise ValueError(f'Invalid domain_id {eff_dom_id!r}')
        dom_name = (next((d['name'] for d in ex_domains if d['id'] == eff_dom_id), None)) or name or eff_dom_id.replace('-', ' ').title()

        batches_dir = ensure_within(kb_root / 'build' / 'batches', kb_root)
        batches_dir.mkdir(parents=True, exist_ok=True)
        synth_dir = _synthesis_dir(kb_root, eff_dom_id)
        synth_dir.mkdir(parents=True, exist_ok=True)
        state_path = ensure_within(batches_dir / 'batch_state.json', kb_root)
        state = read_json(state_path, default={}) if state_path.is_file() else {}

        parse_errors = []
        if inputs:
            _unlink_globs(batches_dir, ('*.in.json', '*.out.json'))
            stale_plan = synth_dir / 'clusters_plan.json'
            if stale_plan.is_file() or stale_plan.is_symlink():
                stale_plan.unlink()
            ingested_papers, parse_errors = ingest_inputs(
                inputs,
                kb_dir=kb_root,
                kb_uid=manifest['kb_uid'],
                domain_id=eff_dom_id,
                workers=cpu_workers,
                existing_used_ids=used_ids if add else None,
            )
            if not add and not ingested_papers:
                err_preview = parse_errors[0]['error'] if parse_errors else 'no supported papers parsed'
                raise ValueError(f'Aborted non-incremental batch build: 0 papers parsed ({err_preview})')
            target_papers = [p for p in ingested_papers if p['source_sha256'] not in known_hashes] if add else ingested_papers
            for p in target_papers:
                p['domains'] = [eff_dom_id]
                # Persist updated domains list back to source checkpoint
                atomic_write_json(ensure_within(kb_root / 'build' / 'sources' / f'{p["source_sha256"]}.json', kb_root), p)
            state = {
                'domain_id': eff_dom_id,
                'domain_name': dom_name,
                'add': bool(add),
                'batch_stage': 'map',
                'target_source_hashes': [p['source_sha256'] for p in target_papers],
                'updated_at': utc_now(),
            }
            atomic_write_json(state_path, state)
        else:
            hashes = state.get('target_source_hashes')
            target_papers = []
            if isinstance(hashes, list):
                for h in hashes:
                    sp = ensure_within(kb_root / 'build' / 'sources' / f'{h}.json', kb_root)
                    if not sp.is_file():
                        raise FileNotFoundError(f'Missing planned batch source checkpoint: {h}')
                    target_papers.append(read_json(sp))
            elif not add:
                for sp in sorted((kb_root / 'build' / 'sources').glob('*.json')):
                    target_papers.append(read_json(sp))
            eff_dom_id = state.get('domain_id') or eff_dom_id
            dom_name = state.get('domain_name') or dom_name
            add = bool(state.get('add', add))
            synth_dir = _synthesis_dir(kb_root, eff_dom_id)
            synth_dir.mkdir(parents=True, exist_ok=True)
            if add:
                ex_domains, ex_papers, ex_entries, used_ids, known_hashes = _load_existing_state(kb_root, manifest, add=True)

        if not target_papers and not add:
            raise ValueError('No target paper sources found; pass --input <path>')

        # Check which papers still need Map cards
        pending_map = []
        for p in target_papers:
            cached = _load_cached_card(kb_root, p['source_sha256'], mode='host-batch')
            if cached is None:
                pending_map.append(p)
            else:
                p['card'] = cached

        if stage == 'map' or (stage == 'auto' and pending_map):
            if not pending_map:
                return {'ok': True, 'stage': 'map', 'shards': [], 'pending': 0, 'note': 'All Map cards already cached; run stage reduce.'}
            _unlink_globs(batches_dir, ('*.in.json', '*.out.json'))
            stale_plan = synth_dir / 'clusters_plan.json'
            if stale_plan.is_file() or stale_plan.is_symlink():
                stale_plan.unlink()
            state = dict(state or {})
            state.update({'domain_id': eff_dom_id, 'domain_name': dom_name, 'add': bool(add), 'batch_stage': 'map', 'updated_at': utc_now()})
            atomic_write_json(state_path, state)
            card_schema = load_schema('kb_paper_card')
            shard_paths = []
            for idx, start in enumerate(range(0, len(pending_map), shard_size), 1):
                chunk = pending_map[start : start + shard_size]
                sid = f'map_{idx:03d}'
                in_path = ensure_within(batches_dir / f'{sid}.in.json', kb_root)
                out_path = ensure_within(batches_dir / f'{sid}.out.json', kb_root)
                atomic_write_json(
                    in_path,
                    {
                        'batch_type': 'map_paper_cards',
                        'shard_id': sid,
                        'kb_dir': str(kb_root),
                        'system_prompt': CARD_SYSTEM_PROMPT,
                        'output_schema': card_schema,
                        'expected_output_file': str(out_path),
                        'expected_output_format': {
                            'shard_id': sid,
                            'batch_type': 'map_paper_cards',
                            'results': [
                                {'paper_id': '<int>', 'source_sha256': '<hex>', 'card': '<kb_paper_card>'}
                            ],
                        },
                        'items': [
                            {
                                'paper_id': p['paper_id'],
                                'source_sha256': p['source_sha256'],
                                'title': p['title'],
                                'reading_basis': p.get('reading_basis', 'pdf_fulltext'),
                                'prompt': build_paper_card_prompt(p),
                            }
                            for p in chunk
                        ],
                    },
                )
                shard_paths.append(str(in_path))
            return {
                'ok': True,
                'stage': 'map',
                'kb_dir': str(kb_root),
                'pending_papers': len(pending_map),
                'shards': shard_paths,
                'parse_errors': parse_errors,
            }

        # Stage 3 -> Prepare Reduce shards
        if pending_map:
            raise ValueError(f'{len(pending_map)} paper(s) still lack Map cards; finish map stage before reduce')

        _unlink_globs(batches_dir, ('reduce_*.in.json', 'reduce_*.out.json'))
        clusters_all = []
        if add:
            new_probs, new_ins = _papers_to_cluster_items(target_papers)
            ex_by_kind = {
                'problem': [e for e in ex_entries if e['kind'] == 'problem' and e.get('unit') == eff_dom_id],
                'insight': [e for e in ex_entries if e['kind'] == 'insight' and e.get('unit') == eff_dom_id],
            }
            for kind, new_items in (('problem', new_probs), ('insight', new_ins)):
                matched, unmatched = match_delta_cards(new_items, ex_by_kind[kind])
                for ex_entry, batch in matched:
                    cid = _cluster_cache_id(kind, batch, existing_entry=ex_entry)
                    clusters_all.append((cid, kind, batch, ex_entry))
                for cl in precluster_items(unmatched):
                    cid = _cluster_cache_id(kind, cl, existing_entry=None)
                    clusters_all.append((cid, kind, cl, None))
        else:
            probs, ins = _papers_to_cluster_items(target_papers)
            for kind, items in (('problem', probs), ('insight', ins)):
                for cl in precluster_items(items):
                    cid = _cluster_cache_id(kind, cl, existing_entry=None)
                    clusters_all.append((cid, kind, cl, None))

        # Save deterministic cluster inputs so `kb ingest-batch` can compile without re-clustering
        plan_path = ensure_within(synth_dir / 'clusters_plan.json', kb_root)
        atomic_write_json(
            plan_path,
            {
                'domain_id': eff_dom_id,
                'domain_name': dom_name,
                'add': bool(add),
                'clusters': [
                    {'cluster_id': cid, 'kind': k, 'items': items, 'existing_entry': ex}
                    for cid, k, items, ex in clusters_all
                ],
            },
        )
        state = dict(state or {})
        state.update({'domain_id': eff_dom_id, 'domain_name': dom_name, 'add': bool(add), 'batch_stage': 'reduce', 'updated_at': utc_now()})
        atomic_write_json(state_path, state)

        pending_clusters = []
        for cid, k, items, ex in clusters_all:
            if _load_cached_synthesis(kb_root, eff_dom_id, cid, mode='host-batch') is None:
                pending_clusters.append((cid, k, items, ex))

        if not pending_clusters:
            return {'ok': True, 'stage': 'reduce', 'shards': [], 'pending': 0, 'note': 'All Reduce clusters ready; run kb ingest-batch.'}

        cluster_schema = load_schema('kb_synthesis_cluster')
        shard_paths = []
        for idx, start in enumerate(range(0, len(pending_clusters), shard_size), 1):
            chunk = pending_clusters[start : start + shard_size]
            sid = f'reduce_{idx:03d}'
            in_path = ensure_within(batches_dir / f'{sid}.in.json', kb_root)
            out_path = ensure_within(batches_dir / f'{sid}.out.json', kb_root)
            atomic_write_json(
                in_path,
                {
                    'batch_type': 'reduce_synthesis',
                    'shard_id': sid,
                    'kb_dir': str(kb_root),
                    'domain_id': eff_dom_id,
                    'system_prompt': SYNTHESIS_SYSTEM_PROMPT,
                    'output_schema': cluster_schema,
                    'expected_output_file': str(out_path),
                    'expected_output_format': {
                        'shard_id': sid,
                        'batch_type': 'reduce_synthesis',
                        'results': [
                            {'cluster_id': '<str>', 'synthesis': '<kb_synthesis_cluster>'}
                        ],
                    },
                    'items': [
                        {
                            'cluster_id': cid,
                            'kind': k,
                            'existing_entry_id': ex['id'] if ex else None,
                            'prompt': build_synthesis_cluster_prompt(k, items, existing_family=ex),
                        }
                        for cid, k, items, ex in chunk
                    ],
                },
            )
            shard_paths.append(str(in_path))
        return {
            'ok': True,
            'stage': 'reduce',
            'kb_dir': str(kb_root),
            'pending_clusters': len(pending_clusters),
            'shards': shard_paths,
        }


def kb_ingest_batch(kb_dir, *, files=None, model_label='host-batch'):
    """Validate and checkpoint `*.out.json` shards from `kb prepare-batch`, compiling `kb.sqlite` once complete."""
    kb_root, manifest = _ensure_kb_initialized(kb_dir)
    lock_path = ensure_within(kb_root / 'build' / '.build.lock', kb_root)
    with locked_file(lock_path):
        batches_dir = ensure_within(kb_root / 'build' / 'batches', kb_root)
        state_path = ensure_within(batches_dir / 'batch_state.json', kb_root)
        state = read_json(state_path, default={}) if state_path.is_file() else {}
        eff_dom_id = state.get('domain_id') or manifest['domains'][0]['id']
        dom_name = state.get('domain_name') or manifest['domains'][0]['name']
        add = bool(state.get('add', False))
        batch_stage = state.get('batch_stage')

        out_files = [Path(f).resolve() for f in files] if files else sorted(batches_dir.glob('*.out.json'))
        plan_path = _synthesis_dir(kb_root, eff_dom_id) / 'clusters_plan.json'
        if not out_files and not (batch_stage == 'reduce' and plan_path.is_file()):
            raise ValueError(f'No batch output files found in {batches_dir}')

        sources_dir = ensure_within(kb_root / 'build' / 'sources', kb_root)
        target_hashes_cfg = state.get('target_source_hashes')
        allowed_hashes = set(target_hashes_cfg) if isinstance(target_hashes_cfg, list) else None
        source_by_sha = {}
        for sp in sorted(sources_dir.glob('*.json')):
            p = read_json(sp)
            if isinstance(p, dict) and p.get('source_sha256'):
                source_by_sha[p['source_sha256']] = p

        # Build strict allowlists from active batch shards / clusters_plan
        active_map_hashes = set(allowed_hashes) if allowed_hashes is not None else set(source_by_sha)
        active_plan = read_json(plan_path, default={}) if plan_path.is_file() else {}
        planned_clusters = {
            c['cluster_id']: c
            for c in (active_plan.get('clusters') or [])
            if isinstance(c, dict) and isinstance(c.get('cluster_id'), str)
        }

        cards_saved = 0
        clusters_saved = 0
        for fp in out_files:
            data = read_json(fp)
            if not isinstance(data, dict) or not isinstance(data.get('results'), list):
                raise ValueError(f'Invalid batch output file {fp}: expected dict with results[]')
            btype = data.get('batch_type')
            if btype == 'map_paper_cards' or fp.name.startswith('map_'):
                for row in data['results']:
                    sha = row.get('source_sha256')
                    card = row.get('card')
                    pid = row.get('paper_id')
                    if sha:
                        if sha not in active_map_hashes or sha not in source_by_sha:
                            raise ValueError(f'{fp}: source_sha256={sha!r} is not part of active batch')
                        matched_p = source_by_sha[sha]
                        if pid is not None and int(matched_p['paper_id']) != int(pid):
                            raise ValueError(f'{fp}: paper_id={pid!r} does not match source_sha256={sha!r}')
                    else:
                        matched_p = next(
                            (source_by_sha[h] for h in active_map_hashes if h in source_by_sha and source_by_sha[h]['paper_id'] == pid),
                            None,
                        )
                        if not matched_p:
                            raise ValueError(f'{fp}: unknown active batch paper_id={pid!r}')
                    _save_cached_card(kb_root, matched_p, card, mode='host-batch', model=model_label)
                    cards_saved += 1
            elif btype == 'reduce_synthesis' or fp.name.startswith('reduce_'):
                for row in data['results']:
                    cid = str(row.get('cluster_id') or '').strip()
                    synth = row.get('synthesis')
                    if not cid or not isinstance(synth, dict):
                        raise ValueError(f'{fp}: reduce result requires cluster_id and synthesis dict')
                    if not planned_clusters or cid not in planned_clusters:
                        raise ValueError(f'{fp}: cluster_id={cid!r} not in active clusters_plan.json')
                    ckind = planned_clusters[cid]['kind']
                    _save_cached_synthesis(kb_root, eff_dom_id, cid, synth, kind=ckind, mode='host-batch', model=model_label)
                    clusters_saved += 1
            else:
                raise ValueError(f'Cannot determine batch_type for {fp}')

        # Compile kb.sqlite atomically only when actively finishing a reduce stage and all planned clusters exist
        compiled = False
        compiled_manifest = None
        if batch_stage == 'reduce' and plan_path.is_file():
            plan = active_plan
            clusters = plan.get('clusters') or []
            cached_synths = [
                (cl, _load_cached_synthesis(kb_root, eff_dom_id, cl['cluster_id'], mode='host-batch'))
                for cl in clusters
            ]
            if all(synth is not None for _, synth in cached_synths):
                ex_domains, ex_papers, ex_entries, _, known_hashes = _load_existing_state(kb_root, manifest, add=add)
                dom_by_id = {d['id']: d for d in ex_domains}
                if eff_dom_id not in dom_by_id:
                    dom_by_id[eff_dom_id] = {
                        'id': eff_dom_id,
                        'name': dom_name,
                        'name_en': dom_name,
                        'name_zh': None,
                        'description': '',
                        'description_en': '',
                        'description_zh': None,
                    }
                hashes = state.get('target_source_hashes')
                if not isinstance(hashes, list):
                    hashes = list(source_by_sha.keys())
                target_papers = []
                for h in hashes:
                    if h not in source_by_sha:
                        raise FileNotFoundError(f'Missing planned source checkpoint {h} while compiling batch reduce')
                    if add and h in known_hashes:
                        continue
                    p = dict(source_by_sha[h])
                    card = _load_cached_card(kb_root, h, mode='host-batch')
                    if card is None:
                        raise ValueError(f'Missing card for {h} while compiling batch reduce')
                    p['card'] = card
                    p['source_card_available'] = True
                    p['domains'] = p.get('domains') or [eff_dom_id]
                    target_papers.append(p)
                all_papers = (ex_papers + target_papers) if add else target_papers
                paper_map = {int(p['paper_id']): p for p in all_papers}

                next_seq = dict(manifest.get('next_seq') or {})
                if not add:
                    next_seq[f'{eff_dom_id}:problem'] = 1
                    next_seq[f'{eff_dom_id}:insight'] = 1

                other_domain_entries = [e for e in ex_entries if e.get('unit') != eff_dom_id] if add else []
                ex_by_kind = {
                    'problem': {e['id']: e for e in ex_entries if e['kind'] == 'problem' and e.get('unit') == eff_dom_id} if add else {},
                    'insight': {e['id']: e for e in ex_entries if e['kind'] == 'insight' and e.get('unit') == eff_dom_id} if add else {},
                }
                by_kind_outputs = {'problem': [], 'insight': []}
                planned_existing_by_kind = {'problem': {}, 'insight': {}}
                for cl, synth_res in cached_synths:
                    by_kind_outputs[cl['kind']].append((cl['items'], synth_res))
                    if isinstance(cl.get('existing_entry'), dict) and cl['existing_entry'].get('id'):
                        planned_existing_by_kind[cl['kind']][cl['existing_entry']['id']] = cl['existing_entry']

                final_entries = list(other_domain_entries)
                for kind in ('problem', 'insight'):
                    mat = _materialize_entries_from_clusters(
                        domain_id=eff_dom_id,
                        domain_name=dom_by_id[eff_dom_id]['name'],
                        kind=kind,
                        cluster_outputs=by_kind_outputs[kind],
                        paper_map=paper_map,
                        next_seq=next_seq,
                        existing_entries_by_id=planned_existing_by_kind[kind],
                    )
                    final_entries.extend(mat)
                    if add:
                        touched = {e['id'] for e in mat}
                        for ex_eid, ex_e in sorted(ex_by_kind[kind].items()):
                            if ex_eid not in touched:
                                final_entries.append(ex_e)

                vectors = {}
                if add:
                    entry_id_set = {e['id'] for e in final_entries}
                    old_vecs, old_emb_model, old_emb_dim = LocalKBStore(kb_root).export_existing_vectors()
                    vectors = {k: v for k, v in old_vecs.items() if k[0] != 'entry' or k[1] in entry_id_set}
                    if vectors and old_emb_model:
                        manifest['embedding_model'] = old_emb_model
                        manifest['embedding_dim'] = old_emb_dim
                else:
                    manifest['embedding_model'] = None
                    manifest['embedding_dim'] = None

                manifest['next_seq'] = next_seq
                compiled_manifest = compile_kb_sqlite(
                    kb_root,
                    manifest=manifest,
                    domains=[dom_by_id[k] for k in sorted(dom_by_id)],
                    papers=all_papers,
                    entries=final_entries,
                    vectors=vectors,
                )
                compiled = True
                if plan_path.is_file() or plan_path.is_symlink():
                    plan_path.unlink()
                if state_path.is_file():
                    state['batch_stage'] = 'compiled'
                    state['updated_at'] = utc_now()
                    atomic_write_json(state_path, state)

        return {
            'ok': True,
            'kb_dir': str(kb_root),
            'cards_saved': cards_saved,
            'clusters_saved': clusters_saved,
            'compiled': compiled,
            'manifest': compiled_manifest,
        }


def kb_status(kb_dir):
    """Inspect build checkpoints and compiled SQLite counts for a local KB."""
    kb_root, sqlite_path, manifest_path = resolve_kb_paths(kb_dir)
    if not manifest_path.is_file():
        raise FileNotFoundError(f'Missing kb.json in {kb_root}')
    manifest = read_json(manifest_path)
    sources_n = len(list((kb_root / 'build' / 'sources').glob('*.json'))) if (kb_root / 'build' / 'sources').is_dir() else 0
    cards_n = len(list((kb_root / 'build' / 'cards').glob('*.json'))) if (kb_root / 'build' / 'cards').is_dir() else 0
    errors_n = len(list((kb_root / 'build' / 'errors').glob('*.json'))) if (kb_root / 'build' / 'errors').is_dir() else 0
    batches_in = len(list((kb_root / 'build' / 'batches').glob('*.in.json'))) if (kb_root / 'build' / 'batches').is_dir() else 0
    batches_out = len(list((kb_root / 'build' / 'batches').glob('*.out.json'))) if (kb_root / 'build' / 'batches').is_dir() else 0
    return {
        'ok': True,
        'kb_dir': str(kb_root),
        'compiled': sqlite_path.is_file(),
        'manifest': manifest,
        'build_checkpoints': {
            'sources': sources_n,
            'cards': cards_n,
            'errors': errors_n,
            'batch_inputs': batches_in,
            'batch_outputs': batches_out,
        },
    }


__all__ = [
    'kb_build',
    'kb_ingest_batch',
    'kb_init',
    'kb_prepare_batch',
    'kb_status',
]
