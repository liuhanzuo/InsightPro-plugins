"""Three-layer schema-backed deterministic validator and review transaction coordinator."""
import json
from pathlib import Path
import re

from .. import CORE_VERSION, PUBLIC_API, SCHEMA_VERSION
from ..artifacts.store import IDEA_CONTENT_KEYS, TaskStore, canonical_idea_content
from ..evidence.ledger import (
    _safe_http_urlsplit,
    arxiv_versions_compatible,
    canonical_arxiv_id,
    canonical_doi,
    extract_paper_row_identities,
    extract_search_snapshot_papers,
    extract_verified_evidence,
    is_search_snapshot_payload,
    normalize_url_for_match,
    parse_arxiv_id,
    resolve_alias_root,
)
from ..schema import validate_schema
from ..utils import content_digest, utc_now

IDEA_REQUIRED_FIELDS = IDEA_CONTENT_KEYS
WORK_REQUIRED_FIELDS = ('title', 'url', 'read_depth', 'source_location', 'overlap', 'difference')
NOVELTY_CORE_FIELDS = (
    'search_queries',
    'closest_work',
    'already_done_test',
    'remaining_contribution',
    'unresolved_risks',
)
NOVELTY_WEB_FIELDS = ('final_search', 'closest_outside_library', 'library_web_crosscheck')
ENTRY_ID_RE = re.compile(r'(?<![\w-])[A-Za-z0-9_-]+-[IP]\d+(?:-s\d+)?')
SCOPE_DISCLAIMER = (
    'Deterministic schema and evidence integrity check only; '
    'passing validate does not establish scientific novelty or correctness.'
)
SCHOLARLY_CAPTURE_TYPES = ('insightpro_api', 'paper', 'web', 'arxiv')
_FULL_TEXT_TOKENS = frozenset({'full', 'fulltext', 'fullpaper', 'complete', 'entire'})
_EXCERPT_TOKENS = frozenset(
    {
        'section',
        'sections',
        'body',
        'method',
        'methods',
        'appendix',
        'pdf',
        'html',
        'results',
        'theorem',
        'proof',
        'experiments',
        'experiment',
        'introduction',
        'conclusion',
    }
)
_CARD_TOKENS = frozenset({'card', 'cards', 'structured', 'insightpro'})
_ABSTRACT_TOKENS = frozenset({'abstract', 'abstracts', 'summary', 'description'})
_METADATA_TOKENS = frozenset({'metadata', 'bibliographic', 'citation', 'index', 'title', 'listing', 'stub'})


def _is_empty(val):
    if val is None:
        return True
    if isinstance(val, str):
        return not val.strip()
    if isinstance(val, (list, dict)):
        return len(val) == 0
    return False


def _issue(layer, code, message, path=''):
    row = {'layer': layer, 'code': code, 'message': message}
    if path:
        row['path'] = path
    return row


def _extract_arxiv_from_url(url):
    return canonical_arxiv_id(url, url_only=True)


def _extract_doi_from_url(url):
    return canonical_doi(url) if normalize_url_for_match(url) else None


def _classify_claimed_depth(read_depth):
    """Classify a `read_depth` descriptor into canonical capability tiers."""
    tokens = set(re.findall(r'[a-z0-9]+', str(read_depth or '').strip().lower()))
    if not tokens:
        return 'unknown'
    if tokens & _FULL_TEXT_TOKENS:
        return 'full_text'
    if (tokens & _EXCERPT_TOKENS) or ((tokens & {'excerpt', 'excerpts'}) and 'abstract' not in tokens):
        return 'excerpt'
    if tokens & _CARD_TOKENS:
        return 'structured_card'
    if tokens & _ABSTRACT_TOKENS:
        return 'abstract'
    if tokens & _METADATA_TOKENS:
        return 'metadata'
    return 'unknown'


def _search_row_supports_depth(paper_item, read_depth):
    """Return `(ok, err)` verifying a search result row supports the claimed `read_depth`."""
    claimed = _classify_claimed_depth(read_depth)
    if claimed == 'metadata':
        return True, None
    if claimed == 'abstract':
        if isinstance(paper_item, dict) and str(paper_item.get('abstract') or paper_item.get('description') or '').strip():
            return True, None
        return (
            False,
            f'Matched search row lacks an abstract/description and cannot back read_depth={read_depth!r}; '
            'fetch the paper via web-fetch or set read_depth to "metadata".',
        )
    return (
        False,
        f'Search snapshot only contains index metadata/abstracts and cannot back read_depth={read_depth!r}; '
        'fetch the source via web-fetch or set read_depth to "abstract"/"metadata".',
    )


def _api_paper_supports_depth(paper_node, read_depth):
    """Return `(ok, err)` verifying an InsightPro API paper node supports the claimed `read_depth`."""
    claimed = _classify_claimed_depth(read_depth)
    if claimed == 'full_text':
        return (
            False,
            f'InsightPro API snapshot does not contain full paper text and cannot back read_depth={read_depth!r}; '
            'use "structured_card" or fetch the paper via web-fetch.',
        )
    if isinstance(paper_node, dict) and paper_node.get('source_card_available') is False:
        if claimed in ('structured_card', 'excerpt'):
            return (
                False,
                f'InsightPro API paper has source_card_available=false (metadata-only) and cannot back read_depth={read_depth!r}.',
            )
        if claimed == 'abstract' and not str(paper_node.get('abstract') or '').strip():
            return (
                False,
                f'Metadata-only InsightPro API paper lacks an abstract and cannot back read_depth={read_depth!r}.',
            )
    return True, None


def _direct_fetch_supports_depth(rec, payload, read_depth):
    """Return `(ok, err)` verifying a direct page/paper capture supports the claimed `read_depth`."""
    claimed = _classify_claimed_depth(read_depth)
    if claimed != 'full_text':
        return True, None
    if isinstance(payload, dict) and payload.get('truncated') is True:
        return (
            False,
            f'Captured excerpt {rec.get("evidence_id")} is truncated and cannot back read_depth={read_depth!r}; '
            'read remaining ranges or set read_depth to "excerpt".',
        )
    urls = [
        str(u).strip()
        for u in (
            rec.get('url') if isinstance(rec, dict) else None,
            ((rec.get('metadata') or {}).get('final_url')) if isinstance(rec, dict) else None,
            payload.get('url') if isinstance(payload, dict) else None,
            payload.get('final_url') if isinstance(payload, dict) else None,
        )
        if u and str(u).strip()
    ]
    parsed_paths = [_safe_http_urlsplit(u) for u in urls]
    valid_paths = [p for p in parsed_paths if p is not None]
    if valid_paths and all(
        (p.hostname or '').lower() in {'arxiv.org', 'www.arxiv.org', 'export.arxiv.org'}
        and re.match(r'^/abs/', p.path or '', flags=re.I)
        for p in valid_paths
    ):
        return (
            False,
            f'arXiv abstract page {rec.get("evidence_id")} is abstract-only and cannot back read_depth={read_depth!r}; '
            'fetch /html/ or PDF or set read_depth to "abstract".',
        )
    return True, None


def _extract_api_paper_from_url(url, api_base_url):
    if not url or not api_base_url:
        return None
    parts = _safe_http_urlsplit(str(url))
    base_parts = _safe_http_urlsplit(str(api_base_url))
    if parts is None or base_parts is None:
        return None
    if (parts.scheme.lower(), parts.netloc.lower()) != (base_parts.scheme.lower(), base_parts.netloc.lower()):
        return None
    m = re.fullmatch(r'/api/v1/papers/([0-9]{1,20})', parts.path or '')
    return m.group(1) if m else None


def _row_contradicts_api_arxiv(item, meta_arxiv, pid_str, raw_meta_arxiv):
    if not meta_arxiv or not isinstance(item, dict):
        return None
    _, row_arx_pairs, _ = extract_paper_row_identities(item)
    row_bases = [base for base, _ in row_arx_pairs if base]
    if row_bases and meta_arxiv not in row_bases:
        return f'paper_id={pid_str} arxiv={raw_meta_arxiv} contradicts matched search row arXiv {row_bases[0]}'
    return None


def _direct_urls_contradict_api_arxiv(rec_urls, meta_arxiv, pid_str, raw_meta_arxiv):
    if not meta_arxiv:
        return None
    found = [canonical_arxiv_id(ru, url_only=True) for ru in rec_urls]
    found = [b for b in found if b]
    if found and meta_arxiv not in found:
        return f'paper_id={pid_str} arxiv={raw_meta_arxiv} contradicts source URL arXiv {found[0]}'
    return None


def _evidence_matches_work(
    rec,
    payload,
    *,
    pid_str,
    url_norm,
    arxiv_id,
    arxiv_ver=None,
    doi=None,
    read_depth=None,
    paper_meta=None,
    ev=None,
):
    """Check whether a verified ledger record actually pertains to the claimed prior work."""
    src_type = rec.get('source_type')
    if src_type not in SCHOLARLY_CAPTURE_TYPES:
        return False, f'evidence_id "{rec.get("evidence_id")}" has source_type={src_type!r}, not external paper/API evidence'

    meta_arxiv = (
        canonical_arxiv_id(str(paper_meta['arxiv']))
        if (isinstance(paper_meta, dict) and paper_meta.get('arxiv'))
        else None
    )
    raw_meta_arxiv = paper_meta.get('arxiv') if isinstance(paper_meta, dict) else None

    if is_search_snapshot_payload(src_type, payload):
        if pid_str and (not ev or pid_str not in ev['papers_by_id']):
            return (
                False,
                f'paper_id={pid_str} is not backed by captured InsightPro API evidence and cannot be certified by search snapshot {rec.get("evidence_id")}',
            )
        p_urls, p_arxiv, p_dois = extract_search_snapshot_papers(payload)
        matched_item = None
        if url_norm and url_norm in p_urls:
            matched_item = p_urls[url_norm]
        elif arxiv_id and arxiv_id in p_arxiv:
            for cap_ver, item in p_arxiv[arxiv_id]:
                if arxiv_versions_compatible(cap_ver, arxiv_ver):
                    matched_item = item
                    break
            if matched_item is None:
                return (
                    False,
                    f'Captured arXiv version in {rec.get("evidence_id")} does not match cited version v{arxiv_ver}',
                )
        elif doi and doi in p_dois:
            matched_item = p_dois[doi]

        if matched_item is not None:
            contradict = _row_contradicts_api_arxiv(matched_item, meta_arxiv, pid_str, raw_meta_arxiv)
            if contradict:
                return False, contradict
            return _search_row_supports_depth(matched_item, read_depth)
        return False, f'Captured snapshot {rec.get("evidence_id")} does not match paper_id/URL/arXiv/DOI of work item'

    rec_urls = {
        normalize_url_for_match(u)
        for u in (
            rec.get('url'),
            (rec.get('metadata') or {}).get('final_url'),
            payload.get('url') if isinstance(payload, dict) else None,
            payload.get('final_url') if isinstance(payload, dict) else None,
        )
        if u
    }

    if src_type == 'insightpro_api':
        if not isinstance(payload, dict):
            return False, f'Captured API snapshot {rec.get("evidence_id")} is not a JSON object'
        from ..evidence.ledger import _visit_api_payload

        p_map, a_map = {}, {}
        _visit_api_payload(payload, {}, p_map, a_map)
        if pid_str:
            if pid_str not in p_map:
                return False, f'API snapshot {rec.get("evidence_id")} does not contain paper_id {pid_str}'
            p_node = p_map[pid_str]
            node_arx = canonical_arxiv_id(str(p_node['arxiv'])) if p_node.get('arxiv') else None
            if arxiv_id and node_arx and node_arx != arxiv_id:
                return False, f'paper_id={pid_str} arxiv={p_node.get("arxiv")} contradicts URL arxiv={arxiv_id}'
            return _api_paper_supports_depth(p_node, read_depth)
        if url_norm and url_norm in rec_urls:
            return _api_paper_supports_depth(None, read_depth)
        if arxiv_id and arxiv_id in a_map:
            return _api_paper_supports_depth(a_map[arxiv_id], read_depth)
        return False, f'Captured snapshot {rec.get("evidence_id")} does not match paper_id/URL/arXiv/DOI of work item'

    if pid_str and (not ev or pid_str not in ev['papers_by_id']):
        return (
            False,
            f'paper_id={pid_str} is not backed by captured InsightPro API evidence and cannot be certified by public fetch {rec.get("evidence_id")}',
        )

    url_matched = bool(url_norm and url_norm in rec_urls)
    if not url_matched and arxiv_id:
        saw_base = False
        for ru in rec_urls:
            cap_base, cap_ver = parse_arxiv_id(ru, url_only=True)
            if cap_base == arxiv_id:
                saw_base = True
                if arxiv_versions_compatible(cap_ver, arxiv_ver):
                    url_matched = True
                    break
        if saw_base and not url_matched:
            return False, f'Captured arXiv version in {rec.get("evidence_id")} does not match cited version v{arxiv_ver}'
    if not url_matched and doi:
        for ru in rec_urls:
            if canonical_doi(ru) == doi:
                url_matched = True
                break

    if url_matched:
        contradict = _direct_urls_contradict_api_arxiv(rec_urls, meta_arxiv, pid_str, raw_meta_arxiv)
        if contradict:
            return False, contradict
        return _direct_fetch_supports_depth(rec, payload, read_depth)

    if not pid_str and not url_norm and not arxiv_id and not doi:
        return False, 'Cannot verify work identity without url or paper_id'
    return False, f'Captured snapshot {rec.get("evidence_id")} does not match paper_id/URL/arXiv/DOI of work item'


def _work_identity_bundle(work, ev, api_base_url=PUBLIC_API):
    """Compute canonical identity fields and alias-resolved key set for one `previous_work` item."""
    url = str(work.get('url') or '').strip()
    norm = normalize_url_for_match(url)
    pid_raw = work.get('paper_id')
    pid_str = str(pid_raw) if pid_raw is not None and not isinstance(pid_raw, bool) and str(pid_raw).strip() else None
    url_pid = _extract_api_paper_from_url(url, api_base_url)
    url_arxiv, url_arxiv_ver = parse_arxiv_id(url, url_only=True)
    url_doi = _extract_doi_from_url(url)
    target_pid = pid_str or url_pid
    paper_meta = ev['papers_by_id'].get(pid_str) if (ev and pid_str) else None

    raw_keys = []
    if target_pid:
        raw_keys.append(f'paper:{target_pid}')
    if url_arxiv:
        raw_keys.append(f'arxiv:{url_arxiv}')
    if url_doi and not url_doi.startswith('10.48550/arxiv.'):
        raw_keys.append(f'doi:{url_doi}')
    if norm:
        raw_keys.append(f'url:{norm}')
    alias_parent = ev.get('alias_parent', {}) if ev else {}
    resolved_keys = [resolve_alias_root(alias_parent, k) for k in raw_keys]
    canonical_key = resolved_keys[0] if resolved_keys else None
    return {
        'url': url,
        'norm': norm,
        'pid_str': pid_str,
        'url_pid': url_pid,
        'target_pid': target_pid,
        'url_arxiv': url_arxiv,
        'url_arxiv_ver': url_arxiv_ver,
        'url_doi': url_doi,
        'paper_meta': paper_meta,
        'canonical_key': canonical_key,
        'resolved_keys': set(resolved_keys),
    }


def _match_previous_work(work, ev, api_base_url=PUBLIC_API):
    """Resolve work canonical key, verify identity consistency, and classify capture level."""
    ident = _work_identity_bundle(work, ev, api_base_url=api_base_url)
    norm = ident['norm']
    pid_str = ident['pid_str']
    url_pid = ident['url_pid']
    target_pid = ident['target_pid']
    url_arxiv = ident['url_arxiv']
    url_arxiv_ver = ident['url_arxiv_ver']
    url_doi = ident['url_doi']
    paper_meta = ident['paper_meta']
    canonical_key = ident['canonical_key']
    read_depth = work.get('read_depth')

    # Check internal identity agreement
    if pid_str and url_pid and pid_str != url_pid:
        return 'conflict', None, f'paper_id={pid_str} contradicts URL paper {url_pid}', None

    meta_arxiv = (
        canonical_arxiv_id(str(paper_meta['arxiv']))
        if (isinstance(paper_meta, dict) and paper_meta.get('arxiv'))
        else None
    )
    raw_meta_arxiv = paper_meta.get('arxiv') if isinstance(paper_meta, dict) else None
    if meta_arxiv and url_arxiv and meta_arxiv != url_arxiv:
        return 'conflict', None, f'paper_id={pid_str} arxiv={raw_meta_arxiv} contradicts URL arxiv={url_arxiv}', None

    if ev and meta_arxiv:
        if norm:
            frec = ev['fetched_urls'].get(norm)
            if frec:
                f_urls = {normalize_url_for_match(frec.get('url')), normalize_url_for_match((frec.get('metadata') or {}).get('final_url'))}
                c_err = _direct_urls_contradict_api_arxiv({u for u in f_urls if u}, meta_arxiv, pid_str, raw_meta_arxiv)
                if c_err:
                    return 'conflict', None, c_err, None
            for _, sitem in ev.get('search_result_urls', {}).get(norm, []):
                c_err = _row_contradicts_api_arxiv(sitem, meta_arxiv, pid_str, raw_meta_arxiv)
                if c_err:
                    return 'conflict', None, c_err, None
        if url_doi:
            for _, sitem in ev.get('search_result_dois', {}).get(url_doi, []):
                c_err = _row_contradicts_api_arxiv(sitem, meta_arxiv, pid_str, raw_meta_arxiv)
                if c_err:
                    return 'conflict', None, c_err, None

    ev_id = work.get('evidence_id')
    if ev_id:
        if ev and ev_id in ev['verified_records_by_id']:
            rec = ev['verified_records_by_id'][ev_id]
            payload = ev['verified_payloads_by_id'].get(ev_id)
            matched, reason = _evidence_matches_work(
                rec,
                payload,
                pid_str=target_pid,
                url_norm=norm,
                arxiv_id=url_arxiv,
                arxiv_ver=url_arxiv_ver,
                doi=url_doi,
                read_depth=read_depth,
                paper_meta=paper_meta,
                ev=ev,
            )
            if not matched:
                return 'inconsistent_ev', ev_id, reason, canonical_key
            return 'captured', ev_id, None, canonical_key
        if ev and ev_id in ev['records_by_id']:
            rec = ev['records_by_id'][ev_id]
            src_type = rec.get('source_type')
            if src_type not in SCHOLARLY_CAPTURE_TYPES:
                return (
                    'inconsistent_ev',
                    ev_id,
                    f'evidence_id "{ev_id}" has source_type={src_type!r}, not external paper/API evidence',
                    canonical_key,
                )
            lvl = rec.get('verification_level', 'unverifiable')
            return ('cited_only' if lvl == 'captured' else lvl), ev_id, None, canonical_key
        return 'unverifiable', ev_id, f'evidence_id "{ev_id}" not captured in ledger', canonical_key

    if target_pid:
        if not (ev and target_pid in ev['papers_by_id']):
            return ('cited_only' if norm else 'unverifiable'), None, None, canonical_key
        api_ok, _ = _api_paper_supports_depth(ev['papers_by_id'][target_pid], read_depth)
        if api_ok:
            return 'captured', f'paper:{target_pid}', None, canonical_key
        # API alone cannot certify deep reads (e.g. full_text); allow corroborating direct public fetch to satisfy it.
        if norm and norm in ev['fetched_urls']:
            rec = ev['fetched_urls'][norm]
            d_ok, _ = _direct_fetch_supports_depth(rec, ev['verified_payloads_by_id'].get(rec['evidence_id']), read_depth)
            if d_ok:
                return 'captured', rec['evidence_id'], None, canonical_key
        if url_arxiv:
            for rec, cap_ver in ev.get('fetched_arxiv', {}).get(url_arxiv, []):
                if arxiv_versions_compatible(cap_ver, url_arxiv_ver):
                    d_ok, _ = _direct_fetch_supports_depth(rec, ev['verified_payloads_by_id'].get(rec['evidence_id']), read_depth)
                    if d_ok:
                        return 'captured', rec['evidence_id'], None, canonical_key
        if url_doi and url_doi in ev.get('fetched_dois', {}):
            rec = ev['fetched_dois'][url_doi]
            d_ok, _ = _direct_fetch_supports_depth(rec, ev['verified_payloads_by_id'].get(rec['evidence_id']), read_depth)
            if d_ok:
                return 'captured', rec['evidence_id'], None, canonical_key
        return ('cited_only' if norm else 'unverifiable'), None, None, canonical_key

    if ev and norm and norm in ev['fetched_urls']:
        rec = ev['fetched_urls'][norm]
        d_ok, _ = _direct_fetch_supports_depth(rec, ev['verified_payloads_by_id'].get(rec['evidence_id']), read_depth)
        if d_ok:
            return 'captured', rec['evidence_id'], None, canonical_key

    if ev and url_arxiv:
        if url_arxiv in ev['papers_by_arxiv']:
            a_ok, _ = _api_paper_supports_depth(ev['papers_by_arxiv'][url_arxiv], read_depth)
            if a_ok:
                return 'captured', f'arxiv:{url_arxiv}', None, canonical_key
        for rec, cap_ver in ev.get('fetched_arxiv', {}).get(url_arxiv, []):
            if arxiv_versions_compatible(cap_ver, url_arxiv_ver):
                d_ok, _ = _direct_fetch_supports_depth(rec, ev['verified_payloads_by_id'].get(rec['evidence_id']), read_depth)
                if d_ok:
                    return 'captured', rec['evidence_id'], None, canonical_key

    if ev and url_doi and url_doi in ev.get('fetched_dois', {}):
        rec = ev['fetched_dois'][url_doi]
        d_ok, _ = _direct_fetch_supports_depth(rec, ev['verified_payloads_by_id'].get(rec['evidence_id']), read_depth)
        if d_ok:
            return 'captured', rec['evidence_id'], None, canonical_key

    if ev:
        candidates = []
        if norm:
            candidates.extend(ev.get('search_result_urls', {}).get(norm, []))
        if url_arxiv:
            for rec, cap_ver, item in ev.get('search_result_arxiv', {}).get(url_arxiv, []):
                if arxiv_versions_compatible(cap_ver, url_arxiv_ver):
                    candidates.append((rec, item))
        if url_doi:
            candidates.extend(ev.get('search_result_dois', {}).get(url_doi, []))
        for rec, item in candidates:
            s_ok, _ = _search_row_supports_depth(item, read_depth)
            if s_ok:
                return 'captured', rec['evidence_id'], None, canonical_key

    return ('cited_only' if norm else 'unverifiable'), None, None, canonical_key


def validate_idea_payload(
    card,
    *,
    task_id='standalone',
    task_meta=None,
    ev=None,
    target_label='idea',
    require_web_crosscheck=False,
    require_insightpro_evidence=True,
    update_store_status=False,
    task_dir=None,
):
    """Run L1 (schema/structure), L2 (evidence integrity), and L3 (status synthesis) on an Idea Card."""
    errors = []
    warnings = []
    task_meta = task_meta or {}
    logging_enabled = bool(task_meta.get('logging_enabled', False)) if task_meta else False
    api_base_url = task_meta.get('api_base_url') or PUBLIC_API

    if not isinstance(card, dict):
        errors.append(_issue('L1', 'INVALID_CARD_TYPE', 'Idea Card must be a JSON object'))
        return {
            'ok': False,
            'status': 'fail',
            'verification_status': 'unverified',
            'task_id': task_id,
            'target': target_label,
            'checked_at': utc_now(),
            'core_version': CORE_VERSION,
            'schema_version': SCHEMA_VERSION,
            'errors': errors,
            'warnings': warnings,
            'checks': {'schema_valid': False},
            'evidence_summary': {},
            'scope_disclaimer': SCOPE_DISCLAIMER,
        }

    # --- Layer 1: Canonical JSON Schema + Structural Completeness ---
    schema_issues = validate_schema(card, 'idea_card')
    for code, msg, path in schema_issues:
        errors.append(_issue('L1', code, msg, path))

    for field in IDEA_REQUIRED_FIELDS:
        if _is_empty(card.get(field)):
            errors.append(_issue('L1', 'MISSING_FIELD', f'Required field "{field}" is missing or empty', field))

    works = card.get('previous_work')
    if isinstance(works, list):
        if len(works) < 3:
            errors.append(
                _issue('L1', 'TOO_FEW_WORKS', f'previous_work lists {len(works)} works; at least 3 required', 'previous_work')
            )
        for idx, w in enumerate(works, 1):
            if not isinstance(w, dict):
                errors.append(
                    _issue('L1', 'INVALID_WORK_ITEM', f'previous_work[{idx}] must be an object', f'previous_work[{idx}]')
                )
                continue
            missing = [k for k in WORK_REQUIRED_FIELDS if _is_empty(w.get(k))]
            if missing:
                errors.append(
                    _issue(
                        'L1',
                        'INCOMPLETE_WORK_ITEM',
                        f'previous_work[{idx}] missing: {", ".join(missing)}',
                        f'previous_work[{idx}]',
                    )
                )

    novelty = card.get('novelty_check')
    missing_web = []
    if isinstance(novelty, dict):
        missing_core = [k for k in NOVELTY_CORE_FIELDS if _is_empty(novelty.get(k))]
        if missing_core:
            errors.append(
                _issue(
                    'L1',
                    'INCOMPLETE_NOVELTY_CHECK',
                    f'novelty_check missing: {", ".join(missing_core)}',
                    'novelty_check',
                )
            )
        missing_web = [k for k in NOVELTY_WEB_FIELDS if _is_empty(novelty.get(k))]
        if missing_web:
            target_list = errors if require_web_crosscheck else warnings
            target_list.append(
                _issue(
                    'L1',
                    'WEB_CROSSCHECK_INCOMPLETE',
                    f'novelty_check lacks web cross-check fields: {", ".join(missing_web)}',
                    'novelty_check',
                )
            )

    # --- Layer 2: Evidence Ledger & Cited-ID Integrity ---
    captured_works = 0
    cited_only_works = []
    unverifiable_works = []
    matched_problem_ids = []
    matched_insight_ids = []
    distinct_work_keys = set()
    waived_entry_check = False
    captured_web_evidence = False

    if ev is None:
        warnings.append(
            _issue(
                'L2',
                'STANDALONE_VALIDATION',
                'Validated without a task evidence ledger; entry IDs and response hashes could not be verified.',
            )
        )
    else:
        for err in ev['integrity_errors']:
            errors.append(_issue('L2', 'EVIDENCE_INTEGRITY_FAILURE', err, 'evidence'))

        prob_str = card.get('problem') if isinstance(card.get('problem'), str) else ''
        mech_str = card.get('mechanism') if isinstance(card.get('mechanism'), str) else ''
        cited_problem_ids = sorted(set(ENTRY_ID_RE.findall(prob_str)))
        cited_insight_ids = sorted(set(ENTRY_ID_RE.findall(mech_str)))

        if not logging_enabled:
            warnings.append(
                _issue(
                    'L2',
                    'LOGGING_DISABLED',
                    'Task evidence logging is disabled or cleared; entry IDs and evidence hashes cannot be verified.',
                    'evidence',
                )
            )
        else:
            entries = ev['entries_by_id']
            unknown = sorted((set(cited_problem_ids) | set(cited_insight_ids)) - set(entries.keys()))
            if unknown:
                errors.append(
                    _issue(
                        'L2',
                        'UNKNOWN_ENTRY_ID',
                        'Cited InsightPro entry IDs lack hash-verified evidence in this task: ' + ', '.join(unknown),
                        'problem/mechanism',
                    )
                )

            matched_problem_ids = [
                eid for eid in cited_problem_ids if eid in entries and entries[eid].get('kind') == 'problem'
            ]
            matched_insight_ids = [
                eid for eid in cited_insight_ids if eid in entries and entries[eid].get('kind') == 'insight'
            ]

            if require_insightpro_evidence:
                if not matched_problem_ids:
                    errors.append(
                        _issue(
                            'L2',
                            'MISSING_PROBLEM_EVIDENCE',
                            'Problem field must cite at least one verified InsightPro problem entry ID from task evidence.',
                            'problem',
                        )
                    )
                if not matched_insight_ids:
                    errors.append(
                        _issue(
                            'L2',
                            'MISSING_INSIGHT_EVIDENCE',
                            'Mechanism field must cite at least one verified InsightPro insight entry ID from task evidence.',
                            'mechanism',
                        )
                    )
            elif not (matched_problem_ids and matched_insight_ids):
                waived_entry_check = True
                warnings.append(
                    _issue(
                        'L2',
                        'WAIVED_ENTRY_ID_CHECK',
                        'InsightPro entry ID requirement was waived via --allow-missing-entry-ids.',
                        'problem/mechanism',
                    )
                )

            primary_domain = task_meta.get('primary_domain')
            if primary_domain and matched_problem_ids:
                on_domain = [
                    eid
                    for eid in matched_problem_ids
                    if entries[eid].get('unit', entries[eid].get('domain_id')) == primary_domain
                ]
                if not on_domain:
                    warnings.append(
                        _issue(
                            'L2',
                            'PRIMARY_DOMAIN_MISMATCH',
                            f'Cited problem IDs {matched_problem_ids} do not belong to primary_domain "{primary_domain}".',
                            'problem',
                        )
                    )

            # Explicit provenance.evidence_ids check
            prov = card.get('provenance') or {}
            if isinstance(prov, dict) and isinstance(prov.get('evidence_ids'), list):
                missing_ev = [
                    eid
                    for eid in prov['evidence_ids']
                    if not isinstance(eid, str) or eid not in ev['records_by_id']
                ]
                if missing_ev:
                    errors.append(
                        _issue(
                            'L2',
                            'UNKNOWN_EVIDENCE_ID',
                            'provenance.evidence_ids not found in task ledger: ' + ', '.join(map(str, missing_ev)),
                            'provenance.evidence_ids',
                        )
                    )

            if isinstance(works, list):
                for idx, w in enumerate(works, 1):
                    if not isinstance(w, dict):
                        continue
                    wev = w.get('evidence_id')
                    if isinstance(wev, str) and wev and wev not in ev['records_by_id']:
                        errors.append(
                            _issue(
                                'L2',
                                'UNKNOWN_EVIDENCE_ID',
                                f'previous_work[{idx}].evidence_id "{wev}" not found in task ledger.',
                                f'previous_work[{idx}].evidence_id',
                            )
                        )
                    level, _, detail, canon_key = _match_previous_work(w, ev, api_base_url=api_base_url)
                    if level != 'conflict':
                        w_keys = _work_identity_bundle(w, ev, api_base_url=api_base_url)['resolved_keys']
                        overlap = sorted(w_keys & distinct_work_keys)
                        if overlap:
                            errors.append(
                                _issue(
                                    'L1',
                                    'DUPLICATE_PREVIOUS_WORK',
                                    f'previous_work[{idx}] repeats canonical work {overlap[0]!r}; cite >= 3 distinct works.',
                                    f'previous_work[{idx}]',
                                )
                            )
                        distinct_work_keys.update(w_keys)
                    elif canon_key:
                        distinct_work_keys.add(canon_key)
                    if level == 'conflict':
                        errors.append(_issue('L2', 'INCONSISTENT_WORK_IDENTITY', detail, f'previous_work[{idx}]'))
                    elif level == 'inconsistent_ev':
                        errors.append(_issue('L2', 'EVIDENCE_WORK_MISMATCH', detail, f'previous_work[{idx}].evidence_id'))
                    elif level == 'captured':
                        captured_works += 1
                    elif level == 'cited_only':
                        cited_only_works.append(w.get('title') or f'item {idx}')
                    else:
                        unverifiable_works.append(w.get('title') or f'item {idx}')

            if cited_only_works:
                warnings.append(
                    _issue(
                        'L2',
                        'CITED_ONLY_WORKS',
                        f'{len(cited_only_works)} previous_work item(s) are cited_only (not captured in evidence ledger): '
                        + '; '.join(cited_only_works[:5]),
                        'previous_work',
                    )
                )
            if unverifiable_works:
                warnings.append(
                    _issue(
                        'L2',
                        'UNVERIFIABLE_WORKS',
                        f'{len(unverifiable_works)} previous_work item(s) lack verifiable URLs or captured evidence: '
                        + '; '.join(unverifiable_works[:5]),
                        'previous_work',
                    )
                )

            captured_web_evidence = bool(ev['web_evidence_records'])
            if not captured_web_evidence:
                target_list = errors if require_web_crosscheck else warnings
                target_list.append(
                    _issue(
                        'L2',
                        'WEB_EVIDENCE_NOT_CAPTURED',
                        'No captured public web/arXiv/paper ledger evidence found for novelty cross-check.',
                        'evidence',
                    )
                )

            if ev['api_failures'] or ev['web_failures']:
                warnings.append(
                    _issue(
                        'L2',
                        'UPSTREAM_RETRIEVAL_FAILURES',
                        f'Recorded retrieval failures ({len(ev["api_failures"])} API, {len(ev["web_failures"])} web); '
                        'do not treat failed lookups as negative novelty evidence.',
                        'evidence',
                    )
                )

    # --- Layer 3: Honest Verification Status Synthesis ---
    has_missing_web = bool(missing_web) or not captured_web_evidence
    has_failures = any(w['code'] == 'UPSTREAM_RETRIEVAL_FAILURES' for w in warnings)

    if errors:
        ok = False
        status = 'fail'
        vstatus = 'unverified'
    elif ev is None or not logging_enabled or ev['stats']['total_records'] == 0:
        ok = True
        status = 'warn'
        vstatus = 'unverified'
    elif (
        ev['stats']['successful_api_calls'] > 0
        and bool(matched_problem_ids and matched_insight_ids)
        and isinstance(works, list)
        and len(works) >= 3
        and len(distinct_work_keys) >= 3
        and captured_works == len(works)
        and not unverifiable_works
        and not cited_only_works
        and not has_missing_web
        and not has_failures
        and not waived_entry_check
    ):
        ok = True
        status = 'pass' if not warnings else 'warn'
        vstatus = 'verified'
    else:
        ok = True
        status = 'warn' if warnings else 'pass'
        vstatus = 'partial'

    checked_at = utc_now()
    content_sha = content_digest(canonical_idea_content(card))
    binding = {
        'idea_id': card.get('idea_id'),
        'version': card.get('version'),
        'content_sha256': content_sha,
        'evidence_generation': task_meta.get('evidence_generation', 1),
        'policy': {
            'require_web_crosscheck': bool(require_web_crosscheck),
            'require_insightpro_evidence': bool(require_insightpro_evidence),
        },
        'verification_status': vstatus,
        'checked_at': checked_at,
    }

    if update_store_status and task_dir and isinstance(card.get('idea_id'), str):
        TaskStore().update_idea_status(
            task_dir,
            card['idea_id'],
            vstatus,
            expected_version=card.get('version'),
            expected_content_sha256=content_sha,
            validation_binding=binding,
        )

    evidence_summary = {
        'logging_enabled': logging_enabled,
        'matched_problem_ids': matched_problem_ids,
        'matched_insight_ids': matched_insight_ids,
        'distinct_previous_work': len(distinct_work_keys),
        'captured_previous_work': captured_works,
        'cited_only_previous_work': len(cited_only_works),
        'unverifiable_previous_work': len(unverifiable_works),
        'captured_web_crosscheck': captured_web_evidence,
        'waived_entry_id_check': waived_entry_check,
        'ledger_stats': ev['stats'] if ev else {},
    }

    checks = {
        'schema_valid': not schema_issues,
        'insightpro_evidence': bool(matched_problem_ids and matched_insight_ids),
        'previous_work_captured': (
            isinstance(works, list) and len(distinct_work_keys) >= 3 and captured_works == len(works)
        ),
        'web_crosscheck_captured': captured_web_evidence and not missing_web,
        'waived_entry_check': waived_entry_check,
    }

    return {
        'ok': ok,
        'status': status,
        'verification_status': vstatus,
        'task_id': task_id,
        'target': target_label,
        'checked_at': checked_at,
        'core_version': CORE_VERSION,
        'schema_version': SCHEMA_VERSION,
        'binding': binding,
        'checks': checks,
        'errors': errors,
        'warnings': warnings,
        'evidence_summary': evidence_summary,
        'scope_disclaimer': SCOPE_DISCLAIMER,
    }


def validate_idea(
    task_dir,
    idea_id_or_card,
    *,
    version=None,
    require_web_crosscheck=False,
    require_insightpro_evidence=True,
    update_store_status=True,
):
    """Validate an Idea Card (by idea_id in `task_dir` or direct dict) across L1/L2/L3."""
    if task_dir is None:
        if not isinstance(idea_id_or_card, dict):
            raise ValueError('Standalone validation without task_dir requires a loaded card dictionary')
        return validate_idea_payload(
            idea_id_or_card,
            task_id='standalone',
            require_web_crosscheck=require_web_crosscheck,
            require_insightpro_evidence=require_insightpro_evidence,
        )

    store = TaskStore()
    tpath = Path(task_dir).resolve()
    meta = store.load_task(tpath)
    ev = extract_verified_evidence(tpath, expected_base_url=meta.get('api_base_url'))

    if isinstance(idea_id_or_card, dict):
        card = idea_id_or_card
        label = card.get('idea_id') or 'idea-file'
        should_update = False
    else:
        card = store.load_idea(tpath, idea_id_or_card, version=version)
        label = f'{card["idea_id"]}@v{card.get("version", "?")}'
        should_update = update_store_status

    return validate_idea_payload(
        card,
        task_id=meta['task_id'],
        task_meta=meta,
        ev=ev,
        target_label=label,
        require_web_crosscheck=require_web_crosscheck,
        require_insightpro_evidence=require_insightpro_evidence,
        update_store_status=should_update,
        task_dir=tpath,
    )


def _chronological_state_before(store, tpath, all_reviews, up_to_seq=None):
    """Compute withdrawn IDs up to strictly before `up_to_seq`."""
    withdrawn = set()
    for prior in all_reviews:
        p_seq = int(prior.get('seq') or 0)
        if up_to_seq is not None and p_seq >= up_to_seq:
            break
        if prior.get('kind') == 'revision_response':
            for dec in prior.get('decisions') or []:
                if isinstance(dec, dict) and dec.get('action') == 'withdraw':
                    withdrawn.add(dec.get('idea_id'))
    return withdrawn


def validate_review(
    task_dir,
    review_or_id,
    *,
    require_web_crosscheck=False,
    require_insightpro_evidence=True,
    _meta=None,
    _ev=None,
):
    """Chronologically validate a critique, revision_response, or selection record."""
    store = TaskStore()
    tpath = Path(task_dir).resolve()
    meta = _meta or store.load_task(tpath)
    ev = _ev or extract_verified_evidence(tpath, expected_base_url=meta.get('api_base_url'))
    all_reviews = store.list_reviews(tpath)

    if isinstance(review_or_id, dict):
        rev = review_or_id
    else:
        matches = [r for r in all_reviews if r.get('review_id') == review_or_id]
        if not matches:
            raise FileNotFoundError(f'Review {review_or_id!r} not found in {tpath}')
        rev = matches[-1]

    errors = []
    warnings = []
    for err in ev['integrity_errors']:
        errors.append(_issue('L2', 'EVIDENCE_INTEGRITY_FAILURE', err, 'evidence'))

    if not isinstance(rev, dict):
        errors.append(_issue('L1', 'INVALID_REVIEW_TYPE', 'Review must be a JSON object'))
        return {
            'ok': False,
            'status': 'fail',
            'verification_status': 'unverified',
            'task_id': meta['task_id'],
            'target': 'review',
            'checked_at': utc_now(),
            'core_version': CORE_VERSION,
            'schema_version': SCHEMA_VERSION,
            'errors': errors,
            'warnings': warnings,
            'evidence_summary': ev['stats'],
            'scope_disclaimer': SCOPE_DISCLAIMER,
        }

    for code, msg, path in validate_schema(rev, 'review'):
        errors.append(_issue('L1', code, msg, path))

    kind = rev.get('kind')
    actor = rev.get('actor')
    rev_seq = int(rev.get('seq')) if isinstance(rev.get('seq'), int) else None
    if kind not in ('critique', 'revision_response', 'selection'):
        errors.append(_issue('L1', 'INVALID_REVIEW_KIND', f'Unsupported review kind: {kind!r}', 'kind'))
    if _is_empty(actor):
        errors.append(_issue('L1', 'MISSING_ACTOR', 'Review requires a non-empty actor identifier', 'actor'))

    existing_ideas = {c['idea_id']: c for c in store.list_ideas(tpath)}
    withdrawn_before = _chronological_state_before(store, tpath, all_reviews, up_to_seq=rev_seq)

    if kind == 'critique':
        notes = rev.get('notes')
        if not isinstance(notes, list) or not notes:
            errors.append(_issue('L1', 'MISSING_NOTES', 'critique requires a non-empty "notes" list', 'notes'))
        else:
            for idx, note in enumerate(notes, 1):
                if not isinstance(note, dict):
                    errors.append(_issue('L1', 'INVALID_NOTE', f'notes[{idx}] must be an object', f'notes[{idx}]'))
                    continue
                ids = note.get('idea_ids')
                if not isinstance(ids, list) or not ids or any(not isinstance(i, str) for i in ids) or len(ids) != len(set(ids)):
                    errors.append(
                        _issue('L1', 'INVALID_IDEA_IDS', f'notes[{idx}] needs unique string idea_ids', f'notes[{idx}]')
                    )
                else:
                    unknown = [cid for cid in ids if cid not in existing_ideas]
                    if unknown:
                        errors.append(
                            _issue('L2', 'UNKNOWN_IDEA_ID', f'notes[{idx}] cites unknown idea_ids: {unknown}', f'notes[{idx}]')
                        )
                if _is_empty(note.get('assessment')) or _is_empty(note.get('suggestion')):
                    errors.append(
                        _issue(
                            'L1',
                            'EMPTY_FEEDBACK',
                            f'notes[{idx}] requires non-empty assessment and suggestion',
                            f'notes[{idx}]',
                        )
                    )

    elif kind == 'revision_response':
        decisions = rev.get('decisions')
        if not isinstance(decisions, list) or not decisions:
            errors.append(_issue('L1', 'MISSING_DECISIONS', 'revision_response requires non-empty "decisions"', 'decisions'))
        else:
            seen_dec = set()
            for idx, dec in enumerate(decisions, 1):
                if not isinstance(dec, dict):
                    errors.append(_issue('L1', 'INVALID_DECISION', f'decisions[{idx}] must be an object', f'decisions[{idx}]'))
                    continue
                cid = dec.get('idea_id')
                action = dec.get('action')
                if not isinstance(cid, str) or not cid:
                    errors.append(_issue('L1', 'INVALID_IDEA_ID', f'decisions[{idx}] needs valid idea_id', f'decisions[{idx}]'))
                    continue
                if cid in seen_dec:
                    errors.append(_issue('L1', 'DUPLICATE_DECISION', f'Duplicate decision for {cid!r}', f'decisions[{idx}]'))
                seen_dec.add(cid)
                if cid not in existing_ideas:
                    errors.append(
                        _issue('L2', 'UNKNOWN_IDEA_ID', f'Decision targets unknown idea_id {cid!r}', f'decisions[{idx}]')
                    )
                    continue
                if action not in ('retain', 'revise', 'withdraw'):
                    errors.append(_issue('L1', 'INVALID_ACTION', f'Invalid action {action!r}', f'decisions[{idx}]'))
                if _is_empty(dec.get('reason')):
                    errors.append(_issue('L1', 'MISSING_REASON', 'Each decision requires a non-empty reason', f'decisions[{idx}]'))
                idea_obj = dec.get('idea')
                if not isinstance(idea_obj, dict):
                    errors.append(_issue('L1', 'MISSING_DECISION_IDEA', 'Decision must include full idea object', f'decisions[{idx}]'))
                    continue
                target_ver = dec.get('target_version')
                try:
                    baseline_card = (
                        store.load_idea(tpath, cid, version=target_ver)
                        if isinstance(target_ver, int)
                        else existing_ideas[cid]
                    )
                except FileNotFoundError as exc:
                    errors.append(_issue('L2', 'UNKNOWN_TARGET_VERSION', str(exc), f'decisions[{idx}].target_version'))
                    continue

                if action in ('retain', 'withdraw'):
                    if canonical_idea_content(idea_obj) != canonical_idea_content(baseline_card):
                        errors.append(
                            _issue(
                                'L1',
                                'MUTATED_ORIGINAL_CARD',
                                f'"{action}" decision for {cid} must preserve original card content unchanged',
                                f'decisions[{idx}].idea',
                            )
                        )
                elif action == 'revise':
                    res_ver = dec.get('resulting_version')
                    if isinstance(res_ver, int):
                        try:
                            stored_res = store.load_idea(tpath, cid, version=res_ver)
                            if canonical_idea_content(stored_res) != canonical_idea_content(idea_obj):
                                errors.append(
                                    _issue(
                                        'L2',
                                        'REVISION_VERSION_MISMATCH',
                                        f'revised {cid}@v{res_ver} on disk does not match review decision payload',
                                        f'decisions[{idx}].resulting_version',
                                    )
                                )
                        except FileNotFoundError as exc:
                            errors.append(_issue('L2', 'MISSING_REVISION_VERSION', str(exc), f'decisions[{idx}].resulting_version'))
                    sub = validate_idea_payload(
                        idea_obj,
                        task_id=meta['task_id'],
                        task_meta=meta,
                        ev=ev,
                        target_label=f'{cid}@revised',
                        require_web_crosscheck=require_web_crosscheck,
                        require_insightpro_evidence=require_insightpro_evidence,
                    )
                    for sub_err in sub['errors']:
                        errors.append(
                            _issue(sub_err['layer'], sub_err['code'], f'revised {cid}: {sub_err["message"]}', f'decisions[{idx}]')
                        )
                    for sub_warn in sub['warnings']:
                        warnings.append(
                            _issue(sub_warn['layer'], sub_warn['code'], f'revised {cid}: {sub_warn["message"]}', f'decisions[{idx}]')
                        )

    elif kind == 'selection':
        selected = rev.get('selected')
        if not isinstance(selected, list) or not selected:
            errors.append(_issue('L1', 'MISSING_SELECTION', 'selection requires non-empty "selected" list', 'selected'))
        else:
            ranks = [row.get('rank') for row in selected if isinstance(row, dict)]
            expected_ranks = list(range(1, len(selected) + 1))
            if ranks != expected_ranks:
                errors.append(
                    _issue('L1', 'INVALID_RANKS', f'Selection ranks must be strictly 1..{len(selected)}, got {ranks}', 'selected')
                )
            chosen = []
            for idx, row in enumerate(selected, 1):
                if not isinstance(row, dict):
                    errors.append(_issue('L1', 'INVALID_SELECTION_ROW', f'selected[{idx}] must be an object', f'selected[{idx}]'))
                    continue
                cid = row.get('idea_id')
                chosen.append(cid)
                if cid not in existing_ideas:
                    errors.append(_issue('L2', 'UNKNOWN_IDEA_ID', f'Selected unknown idea_id {cid!r}', f'selected[{idx}]'))
                elif cid in withdrawn_before:
                    errors.append(_issue('L1', 'SELECTED_WITHDRAWN_IDEA', f'Selected withdrawn idea {cid!r}', f'selected[{idx}]'))
                if _is_empty(row.get('reason')):
                    errors.append(_issue('L1', 'MISSING_SELECTION_REASON', f'selected[{idx}] needs non-empty reason', f'selected[{idx}]'))
            if len(chosen) != len(set(chosen)):
                errors.append(_issue('L1', 'DUPLICATE_SELECTION', 'Selection contains duplicate idea_ids', 'selected'))

    if ev['api_failures'] or ev['web_failures']:
        warnings.append(
            _issue(
                'L2',
                'UPSTREAM_RETRIEVAL_FAILURES',
                f'Recorded retrieval failures ({len(ev["api_failures"])} API, {len(ev["web_failures"])} web).',
                'evidence',
            )
        )

    if errors:
        ok, status, vstatus = False, 'fail', 'unverified'
    elif not meta.get('logging_enabled', True) or ev['stats']['total_records'] == 0:
        ok, status, vstatus = True, 'warn', 'unverified'
    elif ev['stats']['successful_api_calls'] == 0 or warnings:
        ok, status, vstatus = True, 'warn', 'partial'
    else:
        ok, status, vstatus = True, 'pass', 'verified'

    return {
        'ok': ok,
        'status': status,
        'verification_status': vstatus,
        'task_id': meta['task_id'],
        'target': rev.get('review_id') or kind or 'review',
        'checked_at': utc_now(),
        'core_version': CORE_VERSION,
        'schema_version': SCHEMA_VERSION,
        'errors': errors,
        'warnings': warnings,
        'evidence_summary': ev['stats'],
        'scope_disclaimer': SCOPE_DISCLAIMER,
    }


def submit_review(
    task_dir,
    payload,
    *,
    review_id=None,
    actor=None,
    require_web_crosscheck=False,
    require_insightpro_evidence=True,
):
    """Validate a review BEFORE persisting; create immutable new card versions on accepted revisions."""
    store = TaskStore()
    tpath = Path(task_dir).resolve()
    meta = store.load_task(tpath)
    ev = extract_verified_evidence(tpath, expected_base_url=meta.get('api_base_url'))

    if not isinstance(payload, dict):
        rep = validate_review(tpath, payload, _meta=meta, _ev=ev)
        store.save_validation_report(tpath, rep)
        return None, {'error': 'non_object_review'}, rep

    candidate = dict(payload)
    if actor is not None:
        if candidate.get('actor') and candidate['actor'] != actor:
            raise ValueError(f'Review payload actor {candidate["actor"]!r} contradicts explicit actor {actor!r}')
        candidate['actor'] = actor
    effective_actor = candidate.get('actor') or 'main'

    pre_report = validate_review(
        tpath,
        candidate,
        require_web_crosscheck=require_web_crosscheck,
        require_insightpro_evidence=require_insightpro_evidence,
        _meta=meta,
        _ev=ev,
    )
    if not pre_report['ok']:
        store.save_validation_report(tpath, pre_report)
        return None, candidate, pre_report

    # Materialize immutable target/resulting card versions for accepted revision decisions before writing review
    if candidate.get('kind') == 'revision_response':
        latest_versions = {c['idea_id']: c.get('version') for c in store.list_ideas(tpath)}
        updated_decs = []
        for dec in candidate.get('decisions') or []:
            dcopy = dict(dec)
            cid = dcopy['idea_id']
            action = dcopy['action']
            dcopy.setdefault('target_version', latest_versions.get(cid))
            if action == 'revise':
                _, saved_card = store.save_idea(
                    tpath,
                    dcopy['idea'],
                    idea_id=cid,
                    actor=effective_actor,
                    parent_version=dcopy.get('target_version'),
                )
                validate_idea(
                    tpath,
                    cid,
                    version=saved_card['version'],
                    require_web_crosscheck=require_web_crosscheck,
                    require_insightpro_evidence=require_insightpro_evidence,
                )
                dcopy['resulting_version'] = saved_card['version']
                dcopy['idea'] = saved_card
            updated_decs.append(dcopy)
        candidate['decisions'] = updated_decs

    rev_path, saved_rev = store.save_review(tpath, candidate, review_id=review_id, actor=actor)
    final_report = validate_review(
        tpath,
        saved_rev,
        require_web_crosscheck=require_web_crosscheck,
        require_insightpro_evidence=require_insightpro_evidence,
        _meta=meta,
        _ev=ev,
    )
    store.save_validation_report(tpath, final_report)
    return rev_path, saved_rev, final_report


def validate_task(task_dir, *, require_web_crosscheck=False, require_insightpro_evidence=True):
    """Validate an entire task directory (ledger + all latest ideas + all chronological reviews)."""
    store = TaskStore()
    tpath = Path(task_dir).resolve()
    meta = store.load_task(tpath)
    ev = extract_verified_evidence(tpath, expected_base_url=meta.get('api_base_url'))

    ideas = store.list_ideas(tpath)
    reviews = store.list_reviews(tpath)
    errors = []
    warnings = []
    idea_reports = {}
    review_reports = {}

    if not ideas:
        errors.append(_issue('L1', 'NO_IDEAS', 'No saved ideas found in task', 'ideas'))

    for card in ideas:
        rep = validate_idea_payload(
            card,
            task_id=meta['task_id'],
            task_meta=meta,
            ev=ev,
            target_label=f'{card["idea_id"]}@v{card.get("version", "?")}',
            require_web_crosscheck=require_web_crosscheck,
            require_insightpro_evidence=require_insightpro_evidence,
            update_store_status=True,
            task_dir=tpath,
        )
        idea_reports[card['idea_id']] = rep
        errors.extend(rep['errors'])
        warnings.extend(rep['warnings'])

    for rev in reviews:
        rep = validate_review(
            tpath,
            rev,
            require_web_crosscheck=require_web_crosscheck,
            require_insightpro_evidence=require_insightpro_evidence,
            _meta=meta,
            _ev=ev,
        )
        review_reports[rev['review_id']] = rep
        errors.extend(rep['errors'])
        warnings.extend(rep['warnings'])

    def _dedup(items):
        seen = set()
        out = []
        for it in items:
            key = (it['layer'], it['code'], it['message'], it.get('path', ''))
            if key not in seen:
                seen.add(key)
                out.append(it)
        return out

    errors = _dedup(errors)
    warnings = _dedup(warnings)

    if errors:
        ok, status, vstatus = False, 'fail', 'unverified'
    else:
        statuses = [r['verification_status'] for r in idea_reports.values()]
        if not statuses or not meta.get('logging_enabled', True):
            ok, status, vstatus = True, 'warn', 'unverified'
        elif all(s == 'verified' for s in statuses) and not warnings:
            ok, status, vstatus = True, 'pass', 'verified'
        elif any(s in ('verified', 'partial') for s in statuses):
            ok, status, vstatus = True, 'warn' if warnings else 'pass', 'partial'
        else:
            ok, status, vstatus = True, 'warn', 'unverified'

    report = {
        'ok': ok,
        'status': status,
        'verification_status': vstatus,
        'task_id': meta['task_id'],
        'target': 'task',
        'checked_at': utc_now(),
        'core_version': CORE_VERSION,
        'schema_version': SCHEMA_VERSION,
        'errors': errors,
        'warnings': warnings,
        'evidence_summary': ev['stats'],
        'ideas': {k: {'status': v['status'], 'verification_status': v['verification_status']} for k, v in idea_reports.items()},
        'reviews': {k: {'status': v['status'], 'verification_status': v['verification_status']} for k, v in review_reports.items()},
        'scope_disclaimer': SCOPE_DISCLAIMER,
    }
    store.save_validation_report(tpath, report, name='latest-task')
    return report
