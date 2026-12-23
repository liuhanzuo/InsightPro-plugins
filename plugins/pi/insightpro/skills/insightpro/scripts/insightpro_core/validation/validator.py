"""Three-layer schema-backed deterministic validator and review/blueprint transaction coordinator."""
import json
from pathlib import Path
import re
import unicodedata
from urllib.parse import urlsplit

from .. import CORE_VERSION, PUBLIC_API, SCHEMA_VERSION
from ..artifacts.store import (
    BLUEPRINT_CONTENT_KEYS,
    IDEA_CONTENT_KEYS,
    TaskStore,
    canonical_blueprint_content,
    canonical_idea_content,
)
from ..evidence.ledger import (
    ARXIV_HOSTS,
    _safe_http_urlsplit,
    arxiv_versions_compatible,
    canonical_arxiv_id,
    canonical_doi,
    expected_origins_for_task,
    extract_paper_row_identities,
    extract_search_snapshot_papers,
    extract_verified_evidence,
    is_search_snapshot_payload,
    normalize_url_for_match,
    parse_arxiv_id,
    parse_knowledge_origin,
    resolve_alias_root,
)
from ..schema import validate_schema
from ..utils import content_digest, ensure_within, read_json, redact_value, sha256_bytes, utc_now, validate_identifier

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
ENTRY_ID_RE = re.compile(r'(?<![A-Za-z0-9_.-])[A-Za-z0-9_-]+-[IP]\d+(?:-s\d+)?(?![A-Za-z0-9_-])')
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
_DEPTH_RANK = {
    'metadata': 1,
    'abstract': 2,
    'structured_card': 3,
    'excerpt': 4,
    'full_text': 5,
    'unknown': 6,
}


def _title_key(value):
    return ' '.join(unicodedata.normalize('NFKC', str(value or '')).casefold().split())


def titles_match(left, right):
    """Compare paper titles tolerating whitespace normalization, small-caps gaps, and punctuation variants."""
    a, b = _title_key(left), _title_key(right)
    if not a or not b:
        return False
    if a == b or ''.join(a.split()) == ''.join(b.split()):
        return True
    alnum_a = re.sub(r'[\W_]+', '', a)
    alnum_b = re.sub(r'[\W_]+', '', b)
    return len(alnum_a) >= 8 and alnum_a == alnum_b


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


def _is_arxiv_abstract_only_record(rec, payload):
    """Return True when a captured web/paper record only fetched an arXiv `/abs/` landing page."""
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
    valid_paths = [p for p in (_safe_http_urlsplit(u) for u in urls) if p is not None]
    return bool(valid_paths) and all(
        (p.hostname or '').lower() in ARXIV_HOSTS and re.match(r'^/abs/', p.path or '', flags=re.I)
        for p in valid_paths
    )


def _is_kb_fetch_record(rec, payload):
    urls = (
        rec.get('url') if isinstance(rec, dict) else None,
        ((rec.get('metadata') or {}).get('final_url')) if isinstance(rec, dict) else None,
        payload.get('url') if isinstance(payload, dict) else None,
        payload.get('final_url') if isinstance(payload, dict) else None,
    )
    return any((parse_knowledge_origin(u) or (None,))[0] == 'kb' for u in urls if u)


def _direct_fetch_tier(rec, payload):
    return 'index_only' if _is_arxiv_abstract_only_record(rec, payload) else 'fetched'


def _chunks_cover_full_text(ev, source_sha, *, is_kb, target_pid=None, allowed_urls=None):
    """Return True if verified chunk ranges matching `source_sha` cover `[0, total_chars]` contiguously."""
    if not ev or not source_sha:
        return False
    candidates = list(ev.get('fetched_chunks_by_sha', {}).get(source_sha, []) or [])
    if not candidates and is_kb and target_pid:
        candidates = list(ev.get('kb_fetched_by_pid', {}).get(str(target_pid), []) or [])
    spans = []
    expected_total = None
    allowed_url_set = set(allowed_urls) if allowed_urls else None
    for chunk_rec in candidates:
        cp = ev['verified_payloads_by_id'].get(chunk_rec.get('evidence_id'))
        if not isinstance(cp, dict) or cp.get('source_text_sha256') != source_sha:
            continue
        if _is_kb_fetch_record(chunk_rec, cp) is not bool(is_kb):
            continue
        if is_kb:
            if cp.get('reading_basis') == 'abstract_only':
                continue
            if target_pid is not None and str(target_pid).strip() and str(cp.get('paper_id') or '') != str(target_pid):
                continue
        else:
            if _is_arxiv_abstract_only_record(chunk_rec, cp):
                continue
            if allowed_url_set:
                chunk_urls = {
                    u
                    for u in (
                        normalize_url_for_match(chunk_rec.get('url')),
                        normalize_url_for_match((chunk_rec.get('metadata') or {}).get('final_url')),
                        normalize_url_for_match(cp.get('url')),
                        normalize_url_for_match(cp.get('final_url')),
                    )
                    if u
                }
                if not (chunk_urls & allowed_url_set):
                    continue
        ce = cp.get('excerpt_text')
        cret = cp.get('returned_text_sha256')
        if not isinstance(ce, str) or not cret or sha256_bytes(ce) != cret:
            continue
        sc = cp.get('start_char')
        ec = cp.get('end_char')
        tc = cp.get('total_chars')
        if (
            isinstance(sc, int)
            and not isinstance(sc, bool)
            and isinstance(ec, int)
            and not isinstance(ec, bool)
            and isinstance(tc, int)
            and not isinstance(tc, bool)
            and tc > 0
            and 0 <= sc < ec <= tc
            and len(ce) == ec - sc
        ):
            if expected_total is None:
                expected_total = tc
            elif tc != expected_total:
                continue
            spans.append((sc, ec))
    if not spans or expected_total is None:
        return False
    spans.sort()
    covered = 0
    for sc, ec in spans:
        if sc > covered:
            return False
        if ec > covered:
            covered = ec
    return covered >= expected_total


def _kb_chunks_cover_full_text(ev, target_pid, expected_sha):
    """Return True if verified `kb-fetch` ranges for `target_pid` cover `[0, total_chars]` contiguously."""
    return _chunks_cover_full_text(ev, expected_sha, is_kb=True, target_pid=target_pid)


def _direct_fetch_supports_depth(rec, payload, read_depth, *, paper_meta=None, ev=None):
    """Return `(ok, err)` verifying a direct page/paper capture supports the claimed `read_depth`."""
    claimed = _classify_claimed_depth(read_depth)
    if _is_kb_fetch_record(rec, payload):
        if not isinstance(payload, dict):
            return False, f'Local KB fetch {rec.get("evidence_id")} lacks JSON snapshot payload.'
        rbasis = (paper_meta or {}).get('reading_basis') or payload.get('reading_basis')
        if rbasis == 'abstract_only' and claimed in ('full_text', 'excerpt'):
            return (
                False,
                f'Local KB fetch {rec.get("evidence_id")} is abstract-only and cannot back read_depth={read_depth!r}.',
            )
        excerpt = payload.get('excerpt_text')
        ret_sha = payload.get('returned_text_sha256')
        src_sha = payload.get('source_text_sha256')
        if not isinstance(excerpt, str) or not excerpt.strip() or not isinstance(ret_sha, str) or not ret_sha:
            return False, f'Local KB fetch {rec.get("evidence_id")} lacks excerpt_text or returned_text_sha256.'
        if sha256_bytes(excerpt) != ret_sha:
            return False, f'Local KB fetch {rec.get("evidence_id")} excerpt_text fails returned_text_sha256 check.'
        if isinstance(paper_meta, dict):
            expected_sha = paper_meta.get('text_sha256')
            if not isinstance(expected_sha, str) or not expected_sha:
                return False, f'Local KB paper {paper_meta.get("paper_id")} has no stored full text.'
            if src_sha != expected_sha:
                return (
                    False,
                    f'Local KB fetch {rec.get("evidence_id")} source_text_sha256 does not match paper text_sha256.',
                )
            if claimed == 'full_text':
                if payload.get('truncated') is True:
                    if _chunks_cover_full_text(
                        ev, expected_sha, is_kb=True, target_pid=paper_meta.get('paper_id')
                    ):
                        return True, None
                    return (
                        False,
                        f'Captured excerpt {rec.get("evidence_id")} is truncated and cannot back read_depth={read_depth!r}; '
                        'read remaining ranges or set read_depth to "excerpt".',
                    )
                if sha256_bytes(excerpt) != expected_sha:
                    return (
                        False,
                        f'Local KB fetch {rec.get("evidence_id")} excerpt does not cover full paper text_sha256.',
                    )
        elif claimed == 'full_text' and payload.get('truncated') is True:
            pid_fb = payload.get('paper_id')
            if _chunks_cover_full_text(ev, src_sha, is_kb=True, target_pid=pid_fb):
                return True, None
            return (
                False,
                f'Captured excerpt {rec.get("evidence_id")} is truncated and cannot back read_depth={read_depth!r}; '
                'read remaining ranges or set read_depth to "excerpt".',
            )
        return True, None
    if _is_arxiv_abstract_only_record(rec, payload) and claimed in ('full_text', 'excerpt'):
        return (
            False,
            f'arXiv abstract page {rec.get("evidence_id")} is abstract-only and cannot back read_depth={read_depth!r}; '
            'fetch /html/ or PDF or set read_depth to "abstract".',
        )
    if claimed != 'full_text':
        return True, None
    if isinstance(payload, dict) and payload.get('truncated') is True:
        src_sha = payload.get('source_text_sha256')
        allowed_urls = {
            u
            for u in (
                normalize_url_for_match(rec.get('url')),
                normalize_url_for_match((rec.get('metadata') or {}).get('final_url')),
                normalize_url_for_match(payload.get('url')),
                normalize_url_for_match(payload.get('final_url')),
            )
            if u
        }
        if isinstance(src_sha, str) and src_sha and _chunks_cover_full_text(
            ev, src_sha, is_kb=False, allowed_urls=allowed_urls
        ):
            return True, None
        return (
            False,
            f'Captured excerpt {rec.get("evidence_id")} is truncated and cannot back read_depth={read_depth!r}; '
            'read remaining ranges or set read_depth to "excerpt".',
        )
    return True, None


def _extract_api_paper_from_url(url, allowed_origins):
    if not url or not allowed_origins:
        return None
    origins_seq = (allowed_origins,) if isinstance(allowed_origins, str) else tuple(allowed_origins)
    url_origin = parse_knowledge_origin(str(url))
    if url_origin is None:
        return None
    allowed_set = {parse_knowledge_origin(str(o)) for o in origins_seq if o}
    allowed_set.discard(None)
    if url_origin not in allowed_set:
        return None
    parts = urlsplit(str(url).strip())
    m = re.fullmatch(r'/api/v1/papers/([0-9]{1,20})(?:/text)?', parts.path or '')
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
    work_title=None,
    paper_meta=None,
    ev=None,
):
    """Check whether a verified ledger record pertains to the claimed work and return `(ok, reason, backing_tier)`."""
    src_type = rec.get('source_type')
    if src_type not in SCHOLARLY_CAPTURE_TYPES:
        return False, f'evidence_id "{rec.get("evidence_id")}" has source_type={src_type!r}, not external paper/API evidence', None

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
                None,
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
                    None,
                )
        elif doi and doi in p_dois:
            matched_item = p_dois[doi]

        if matched_item is not None:
            contradict = _row_contradicts_api_arxiv(matched_item, meta_arxiv, pid_str, raw_meta_arxiv)
            if contradict:
                return False, contradict, None
            ok, err = _search_row_supports_depth(matched_item, read_depth)
            return ok, err, ('index_only' if ok else None)
        return False, f'Captured snapshot {rec.get("evidence_id")} does not match paper_id/URL/arXiv/DOI of work item', None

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
            return False, f'Captured API snapshot {rec.get("evidence_id")} is not a JSON object', None
        from ..evidence.ledger import _visit_api_payload

        p_map, a_map = {}, {}
        _visit_api_payload(payload, {}, p_map, a_map)
        if pid_str:
            if pid_str not in p_map:
                return False, f'API snapshot {rec.get("evidence_id")} does not contain paper_id {pid_str}', None
            p_node = p_map[pid_str]
            node_arx = canonical_arxiv_id(str(p_node['arxiv'])) if p_node.get('arxiv') else None
            if arxiv_id and node_arx and node_arx != arxiv_id:
                return False, f'paper_id={pid_str} arxiv={p_node.get("arxiv")} contradicts URL arxiv={arxiv_id}', None
            if work_title and p_node.get('title') and not titles_match(p_node['title'], work_title):
                return (
                    False,
                    f'paper_id={pid_str} title {work_title!r} does not match InsightPro library title {p_node["title"]!r}',
                    None,
                )
            ok, err = _api_paper_supports_depth(p_node, read_depth)
            tier = ('index_only' if p_node.get('source_card_available') is False else 'api_card') if ok else None
            return ok, err, tier
        if url_norm and url_norm in rec_urls:
            ok, err = _api_paper_supports_depth(None, read_depth)
            return ok, err, ('api_card' if ok else None)
        if arxiv_id and arxiv_id in a_map:
            p_node = a_map[arxiv_id]
            if work_title and p_node.get('title') and not titles_match(p_node['title'], work_title):
                return (
                    False,
                    f'arxiv={arxiv_id} title {work_title!r} does not match InsightPro library title {p_node["title"]!r}',
                    None,
                )
            ok, err = _api_paper_supports_depth(p_node, read_depth)
            tier = ('index_only' if p_node.get('source_card_available') is False else 'api_card') if ok else None
            return ok, err, tier
        return False, f'Captured snapshot {rec.get("evidence_id")} does not match paper_id/URL/arXiv/DOI of work item', None

    if pid_str and (not ev or pid_str not in ev['papers_by_id']):
        return (
            False,
            f'paper_id={pid_str} is not backed by captured InsightPro API evidence and cannot be certified by public fetch {rec.get("evidence_id")}',
            None,
        )

    url_matched = bool(url_norm and url_norm in rec_urls)
    if not url_matched and pid_str and _is_kb_fetch_record(rec, payload):
        rec_pid = None
        for ru in rec_urls:
            rec_pid = _extract_api_paper_from_url(ru, list(rec_urls))
            if rec_pid:
                break
        if rec_pid == pid_str:
            url_matched = True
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
            return False, f'Captured arXiv version in {rec.get("evidence_id")} does not match cited version v{arxiv_ver}', None
    if not url_matched and doi:
        for ru in rec_urls:
            if canonical_doi(ru) == doi:
                url_matched = True
                break

    if url_matched:
        contradict = _direct_urls_contradict_api_arxiv(rec_urls, meta_arxiv, pid_str, raw_meta_arxiv)
        if contradict:
            return False, contradict, None
        ok, err = _direct_fetch_supports_depth(rec, payload, read_depth, paper_meta=paper_meta, ev=ev)
        return ok, err, (_direct_fetch_tier(rec, payload) if ok else None)

    if not pid_str and not url_norm and not arxiv_id and not doi:
        return False, 'Cannot verify work identity without url or paper_id', None
    return False, f'Captured snapshot {rec.get("evidence_id")} does not match paper_id/URL/arXiv/DOI of work item', None


def _work_identity_bundle(work, ev, api_base_url=PUBLIC_API, allowed_origins=None):
    """Compute canonical identity fields and alias-resolved key set for one `previous_work` item."""
    url = str(work.get('url') or '').strip()
    norm = normalize_url_for_match(url)
    pid_raw = work.get('paper_id')
    pid_str = str(pid_raw) if pid_raw is not None and not isinstance(pid_raw, bool) and str(pid_raw).strip() else None
    origins = allowed_origins if allowed_origins is not None else ([api_base_url] if api_base_url else [PUBLIC_API])
    url_pid = _extract_api_paper_from_url(url, origins)
    url_arxiv, url_arxiv_ver = parse_arxiv_id(url, url_only=True)
    url_doi = _extract_doi_from_url(url)
    target_pid = pid_str or url_pid
    paper_meta = ev['papers_by_id'].get(target_pid) if (ev and target_pid) else None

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


def _has_compatible_direct_fetch(
    ev, norm, url_arxiv, url_arxiv_ver, url_doi, read_depth, *, target_pid=None, paper_meta=None
):
    """Return True if a direct fetched full-body public or local-KB source supports `read_depth` for this work."""
    if not ev:
        return False
    if norm and norm in ev['fetched_urls']:
        rec = ev['fetched_urls'][norm]
        payload = ev['verified_payloads_by_id'].get(rec['evidence_id'])
        d_ok, _ = _direct_fetch_supports_depth(rec, payload, read_depth, paper_meta=paper_meta, ev=ev)
        if d_ok and not _is_arxiv_abstract_only_record(rec, payload):
            return True
    if target_pid:
        for rec in ev.get('kb_fetched_by_pid', {}).get(target_pid, []):
            payload = ev['verified_payloads_by_id'].get(rec['evidence_id'])
            d_ok, _ = _direct_fetch_supports_depth(rec, payload, read_depth, paper_meta=paper_meta, ev=ev)
            if d_ok:
                return True
    if url_arxiv:
        for rec, cap_ver in ev.get('fetched_arxiv', {}).get(url_arxiv, []):
            if arxiv_versions_compatible(cap_ver, url_arxiv_ver):
                payload = ev['verified_payloads_by_id'].get(rec['evidence_id'])
                d_ok, _ = _direct_fetch_supports_depth(rec, payload, read_depth, paper_meta=paper_meta, ev=ev)
                if d_ok and not _is_arxiv_abstract_only_record(rec, payload):
                    return True
    if url_doi and url_doi in ev.get('fetched_dois', {}):
        rec = ev['fetched_dois'][url_doi]
        payload = ev['verified_payloads_by_id'].get(rec['evidence_id'])
        d_ok, _ = _direct_fetch_supports_depth(rec, payload, read_depth, paper_meta=paper_meta, ev=ev)
        if d_ok and not _is_arxiv_abstract_only_record(rec, payload):
            return True
    return False


def _match_previous_work(work, ev, api_base_url=PUBLIC_API, allowed_origins=None):
    """Resolve work canonical key, verify identity consistency, and classify `(level, ref_id, detail, canonical_key, backing_tier)`."""
    ident = _work_identity_bundle(work, ev, api_base_url=api_base_url, allowed_origins=allowed_origins)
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
    work_title = str(work.get('title') or '').strip()

    alias_parent = ev.get('alias_parent', {}) if ev else {}
    pid_canon = resolve_alias_root(alias_parent, f'paper:{target_pid}') if target_pid else canonical_key

    # Check internal identity agreement
    if pid_str and url_pid and pid_str != url_pid:
        return 'conflict', None, f'paper_id={pid_str} contradicts URL paper {url_pid}', pid_canon, None

    meta_arxiv = (
        canonical_arxiv_id(str(paper_meta['arxiv']))
        if (isinstance(paper_meta, dict) and paper_meta.get('arxiv'))
        else None
    )
    raw_meta_arxiv = paper_meta.get('arxiv') if isinstance(paper_meta, dict) else None
    if meta_arxiv and url_arxiv and meta_arxiv != url_arxiv:
        return 'conflict', None, f'paper_id={target_pid} arxiv={raw_meta_arxiv} contradicts URL arxiv={url_arxiv}', pid_canon, None

    meta_doi = (
        canonical_doi(str(paper_meta['doi']))
        if (isinstance(paper_meta, dict) and paper_meta.get('doi'))
        else None
    )
    if meta_doi and url_doi and meta_doi != url_doi:
        return 'conflict', None, f'paper_id={target_pid} doi={paper_meta.get("doi")} contradicts URL doi={url_doi}', pid_canon, None

    if isinstance(paper_meta, dict) and paper_meta.get('title') and work_title:
        if not titles_match(paper_meta['title'], work_title):
            return (
                'conflict',
                None,
                f'paper_id={target_pid} title {work_title!r} does not match InsightPro library title {paper_meta["title"]!r}',
                pid_canon,
                None,
            )

    if ev and meta_arxiv:
        if norm:
            frec = ev['fetched_urls'].get(norm)
            if frec:
                f_urls = {normalize_url_for_match(frec.get('url')), normalize_url_for_match((frec.get('metadata') or {}).get('final_url'))}
                c_err = _direct_urls_contradict_api_arxiv({u for u in f_urls if u}, meta_arxiv, target_pid, raw_meta_arxiv)
                if c_err:
                    return 'conflict', None, c_err, pid_canon, None
            for _, sitem in ev.get('search_result_urls', {}).get(norm, []):
                c_err = _row_contradicts_api_arxiv(sitem, meta_arxiv, target_pid, raw_meta_arxiv)
                if c_err:
                    return 'conflict', None, c_err, pid_canon, None
        if url_doi:
            for _, sitem in ev.get('search_result_dois', {}).get(url_doi, []):
                c_err = _row_contradicts_api_arxiv(sitem, meta_arxiv, target_pid, raw_meta_arxiv)
                if c_err:
                    return 'conflict', None, c_err, pid_canon, None

    ev_id = work.get('evidence_id')
    if ev_id:
        if ev and ev_id in ev['verified_records_by_id']:
            rec = ev['verified_records_by_id'][ev_id]
            payload = ev['verified_payloads_by_id'].get(ev_id)
            matched, reason, tier = _evidence_matches_work(
                rec,
                payload,
                pid_str=target_pid,
                url_norm=norm,
                arxiv_id=url_arxiv,
                arxiv_ver=url_arxiv_ver,
                doi=url_doi,
                read_depth=read_depth,
                work_title=work_title,
                paper_meta=paper_meta,
                ev=ev,
            )
            if not matched:
                return 'inconsistent_ev', ev_id, reason, canonical_key, None
            if tier != 'fetched' and _has_compatible_direct_fetch(
                ev,
                norm,
                url_arxiv or meta_arxiv,
                url_arxiv_ver,
                url_doi,
                read_depth,
                target_pid=target_pid,
                paper_meta=paper_meta,
            ):
                tier = 'fetched'
            return 'captured', ev_id, None, canonical_key, tier
        if ev and ev_id in ev['records_by_id']:
            rec = ev['records_by_id'][ev_id]
            src_type = rec.get('source_type')
            if src_type not in SCHOLARLY_CAPTURE_TYPES:
                return (
                    'inconsistent_ev',
                    ev_id,
                    f'evidence_id "{ev_id}" has source_type={src_type!r}, not external paper/API evidence',
                    canonical_key,
                    None,
                )
            lvl = rec.get('verification_level', 'unverifiable')
            return ('cited_only' if lvl == 'captured' else lvl), ev_id, None, canonical_key, None
        return 'unverifiable', ev_id, f'evidence_id "{ev_id}" not captured in ledger', canonical_key, None

    if target_pid:
        if not (ev and target_pid in ev['papers_by_id']):
            return ('cited_only' if norm else 'unverifiable'), None, None, canonical_key, None
        p_node = ev['papers_by_id'][target_pid]
        api_ok, _ = _api_paper_supports_depth(p_node, read_depth)
        if api_ok:
            tier = (
                'fetched'
                if _has_compatible_direct_fetch(
                    ev,
                    norm,
                    url_arxiv or meta_arxiv,
                    url_arxiv_ver,
                    url_doi,
                    read_depth,
                    target_pid=target_pid,
                    paper_meta=p_node,
                )
                else ('index_only' if p_node.get('source_card_available') is False else 'api_card')
            )
            return 'captured', f'paper:{target_pid}', None, canonical_key, tier
        # API alone cannot certify deep reads (e.g. full_text); allow corroborating direct public or KB fetch to satisfy it.
        if norm and norm in ev['fetched_urls']:
            rec = ev['fetched_urls'][norm]
            payload = ev['verified_payloads_by_id'].get(rec['evidence_id'])
            d_ok, _ = _direct_fetch_supports_depth(rec, payload, read_depth, paper_meta=p_node, ev=ev)
            if d_ok:
                return 'captured', rec['evidence_id'], None, canonical_key, _direct_fetch_tier(rec, payload)
        for rec in ev.get('kb_fetched_by_pid', {}).get(target_pid, []):
            payload = ev['verified_payloads_by_id'].get(rec['evidence_id'])
            d_ok, _ = _direct_fetch_supports_depth(rec, payload, read_depth, paper_meta=p_node, ev=ev)
            if d_ok:
                return 'captured', rec['evidence_id'], None, canonical_key, _direct_fetch_tier(rec, payload)
        if url_arxiv:
            for rec, cap_ver in ev.get('fetched_arxiv', {}).get(url_arxiv, []):
                if arxiv_versions_compatible(cap_ver, url_arxiv_ver):
                    payload = ev['verified_payloads_by_id'].get(rec['evidence_id'])
                    d_ok, _ = _direct_fetch_supports_depth(rec, payload, read_depth, paper_meta=p_node, ev=ev)
                    if d_ok:
                        return 'captured', rec['evidence_id'], None, canonical_key, _direct_fetch_tier(rec, payload)
        if url_doi and url_doi in ev.get('fetched_dois', {}):
            rec = ev['fetched_dois'][url_doi]
            payload = ev['verified_payloads_by_id'].get(rec['evidence_id'])
            d_ok, _ = _direct_fetch_supports_depth(rec, payload, read_depth, paper_meta=p_node, ev=ev)
            if d_ok:
                return 'captured', rec['evidence_id'], None, canonical_key, _direct_fetch_tier(rec, payload)
        return ('cited_only' if norm else 'unverifiable'), None, None, canonical_key, None

    if ev and norm and norm in ev['fetched_urls']:
        rec = ev['fetched_urls'][norm]
        payload = ev['verified_payloads_by_id'].get(rec['evidence_id'])
        d_ok, _ = _direct_fetch_supports_depth(rec, payload, read_depth, ev=ev)
        if d_ok:
            return 'captured', rec['evidence_id'], None, canonical_key, _direct_fetch_tier(rec, payload)

    if ev and url_arxiv:
        if url_arxiv in ev['papers_by_arxiv']:
            p_node = ev['papers_by_arxiv'][url_arxiv]
            a_ok, _ = _api_paper_supports_depth(p_node, read_depth)
            if a_ok:
                tier = (
                    'fetched'
                    if _has_compatible_direct_fetch(
                        ev, norm, url_arxiv, url_arxiv_ver, url_doi, read_depth, paper_meta=p_node
                    )
                    else ('index_only' if p_node.get('source_card_available') is False else 'api_card')
                )
                return 'captured', f'arxiv:{url_arxiv}', None, canonical_key, tier
        for rec, cap_ver in ev.get('fetched_arxiv', {}).get(url_arxiv, []):
            if arxiv_versions_compatible(cap_ver, url_arxiv_ver):
                payload = ev['verified_payloads_by_id'].get(rec['evidence_id'])
                d_ok, _ = _direct_fetch_supports_depth(rec, payload, read_depth, ev=ev)
                if d_ok:
                    return 'captured', rec['evidence_id'], None, canonical_key, _direct_fetch_tier(rec, payload)

    if ev and url_doi and url_doi in ev.get('fetched_dois', {}):
        rec = ev['fetched_dois'][url_doi]
        payload = ev['verified_payloads_by_id'].get(rec['evidence_id'])
        d_ok, _ = _direct_fetch_supports_depth(rec, payload, read_depth, ev=ev)
        if d_ok:
            return 'captured', rec['evidence_id'], None, canonical_key, _direct_fetch_tier(rec, payload)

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
                return 'captured', rec['evidence_id'], None, canonical_key, 'index_only'

    return ('cited_only' if norm else 'unverifiable'), None, None, canonical_key, None


def validate_idea_payload(
    card,
    *,
    task_id='standalone',
    task_meta=None,
    ev=None,
    target_label='idea',
    require_web_crosscheck=False,
    require_insightpro_evidence=True,
    min_fetched_works=0,
    update_store_status=False,
    task_dir=None,
):
    """Run L1 (schema/structure), L2 (evidence integrity), and L3 (status synthesis) on an Idea Card."""
    errors = []
    warnings = []
    task_meta = task_meta or {}
    logging_enabled = bool(task_meta.get('logging_enabled', False)) if task_meta else False
    allowed_origins = expected_origins_for_task(task_meta) or [PUBLIC_API]
    api_base_url = allowed_origins[0]
    min_fetched_works = max(0, int(min_fetched_works or 0))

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
    fetched_works = 0
    api_card_works = 0
    index_only_works = 0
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
                    level, _, detail, canon_key, tier = _match_previous_work(
                        w, ev, api_base_url=api_base_url, allowed_origins=allowed_origins
                    )
                    if level != 'conflict':
                        w_keys = _work_identity_bundle(
                            w, ev, api_base_url=api_base_url, allowed_origins=allowed_origins
                        )['resolved_keys']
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
                        if canon_key in distinct_work_keys:
                            errors.append(
                                _issue(
                                    'L1',
                                    'DUPLICATE_PREVIOUS_WORK',
                                    f'previous_work[{idx}] repeats canonical work {canon_key!r}; cite >= 3 distinct works.',
                                    f'previous_work[{idx}]',
                                )
                            )
                        distinct_work_keys.add(canon_key)
                    if level == 'conflict':
                        errors.append(_issue('L2', 'INCONSISTENT_WORK_IDENTITY', detail, f'previous_work[{idx}]'))
                    elif level == 'inconsistent_ev':
                        errors.append(_issue('L2', 'EVIDENCE_WORK_MISMATCH', detail, f'previous_work[{idx}].evidence_id'))
                    elif level == 'captured':
                        captured_works += 1
                        if tier == 'fetched':
                            fetched_works += 1
                        elif tier == 'api_card':
                            api_card_works += 1
                        else:
                            index_only_works += 1
                    elif level == 'cited_only':
                        cited_only_works.append(w.get('title') or f'item {idx}')
                    else:
                        unverifiable_works.append(w.get('title') or f'item {idx}')

            if isinstance(works, list) and len(works) >= 3 and captured_works > 0 and fetched_works == 0 and api_card_works == 0:
                warnings.append(
                    _issue(
                        'L2',
                        'INDEX_ONLY_PREVIOUS_WORK',
                        'Captured previous_work entries are backed only by search snippets or metadata-only records; '
                        'fetch source excerpts via `web-fetch` or inspect InsightPro structured cards.',
                        'previous_work',
                    )
                )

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

    if min_fetched_works > 0 and fetched_works < min_fetched_works:
        errors.append(
            _issue(
                'L2',
                'INSUFFICIENT_FETCHED_WORKS',
                f'Only {fetched_works} previous_work item(s) backed by direct fetched sources; at least {min_fetched_works} required.',
                'previous_work',
            )
        )

    # --- Layer 3: Honest Verification Status Synthesis ---
    has_missing_web = bool(missing_web) or not captured_web_evidence
    has_failures = any(w['code'] == 'UPSTREAM_RETRIEVAL_FAILURES' for w in warnings)
    has_index_only = any(w['code'] == 'INDEX_ONLY_PREVIOUS_WORK' for w in warnings)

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
        and not has_index_only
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
            'min_fetched_works': min_fetched_works,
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
            expected_generation=task_meta.get('evidence_generation', 1),
        )

    evidence_summary = {
        'logging_enabled': logging_enabled,
        'matched_problem_ids': matched_problem_ids,
        'matched_insight_ids': matched_insight_ids,
        'distinct_previous_work': len(distinct_work_keys),
        'captured_previous_work': captured_works,
        'fetched_previous_work': fetched_works,
        'api_card_previous_work': api_card_works,
        'index_only_previous_work': index_only_works,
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
        'min_fetched_works_met': fetched_works >= min_fetched_works,
    }

    return {
        'ok': ok,
        'status': status,
        'verification_status': vstatus,
        'task_id': task_id,
        'target': target_label,
        'checked_at': checked_at,
        'evidence_generation': task_meta.get('evidence_generation', 1),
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
    min_fetched_works=0,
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
            min_fetched_works=min_fetched_works,
        )

    store = TaskStore()
    tpath = Path(task_dir).resolve()
    meta = store.load_task(tpath)
    ev = extract_verified_evidence(tpath, expected_base_url=meta.get('api_base_url'), allowed_origins=expected_origins_for_task(meta))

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
        min_fetched_works=min_fetched_works,
        update_store_status=should_update,
        task_dir=tpath,
    )


def _chronological_state_before(store, tpath, all_reviews, up_to_seq=None, *, card_owners=None):
    """Compute withdrawn IDs up to strictly before `up_to_seq`."""
    withdrawn = set()
    for prior in all_reviews:
        if not isinstance(prior, dict):
            continue
        p_seq = _safe_review_seq(prior)
        if up_to_seq is not None and (p_seq is None or p_seq >= up_to_seq):
            continue
        if prior.get('kind') == 'revision_response':
            raw_actor = prior.get('actor')
            ractor = raw_actor.strip() if isinstance(raw_actor, str) and raw_actor.strip() else None
            for dec in prior.get('decisions') or []:
                if not isinstance(dec, dict) or dec.get('action') != 'withdraw':
                    continue
                cid = dec.get('idea_id')
                owner = card_owners.get(cid) if isinstance(card_owners, dict) else None
                if owner and ractor and owner != ractor:
                    continue
                withdrawn.add(cid)
    return withdrawn


def _safe_review_seq(review):
    seq = review.get('seq') if isinstance(review, dict) else None
    return seq if isinstance(seq, int) and not isinstance(seq, bool) else None


def _resolve_card_owners(existing_ideas, ownership):
    return {
        cid: (ownership.get(cid) or {}).get('owner')
        or (c.get('provenance') or {}).get('origin_actor')
        or (c.get('provenance') or {}).get('actor')
        for cid, c in existing_ideas.items()
    }


def _active_idea_authors(existing_ideas, ownership, card_owners, withdrawn_ids):
    idea_authors = set()
    for cid in existing_ideas:
        if cid in withdrawn_ids:
            continue
        authors_for_cid = (ownership.get(cid) or {}).get('all_authors')
        if authors_for_cid:
            idea_authors.update(authors_for_cid)
        elif card_owners.get(cid):
            idea_authors.add(card_owners[cid])
    return idea_authors


def _decision_covered_version(dec, action):
    if action == 'revise':
        rv = dec.get('resulting_version')
        if isinstance(rv, int) and not isinstance(rv, bool):
            return rv
    tv = dec.get('target_version')
    return tv if isinstance(tv, int) and not isinstance(tv, bool) else None


def compute_collaboration_coverage(task_dir, *, store=None, ideas=None, ownership=None, reviews=None, up_to_seq=None):
    """Inspect peer critique, chronological critic responses, latest-version decisions, and independent selection."""
    tpath = Path(task_dir).resolve()
    store = store or TaskStore()
    ideas = store.list_ideas(tpath) if ideas is None else ideas
    ownership = store.list_idea_ownership(tpath) if ownership is None else ownership
    reviews = store.list_reviews(tpath) if reviews is None else reviews

    existing_ideas = {c['idea_id']: c for c in ideas if isinstance(c, dict) and c.get('idea_id')}
    card_owners = _resolve_card_owners(existing_ideas, ownership)
    owned_ideas_by_actor = {}
    for cid in sorted(existing_ideas):
        owner = card_owners.get(cid)
        if owner:
            owned_ideas_by_actor.setdefault(owner, []).append(cid)

    peer_critics_by_idea = {cid: set() for cid in existing_ideas}
    pending_critics_by_owner = {}
    decided_version_by_idea = {}
    withdrawn_ideas = set()
    selection_reviews = []
    independent_selection_reviews = []
    latest_selection_is_current = False
    latest_selection_is_independent = False

    for rev in reviews:
        if not isinstance(rev, dict):
            continue
        r_seq = _safe_review_seq(rev)
        if up_to_seq is not None and (r_seq is None or r_seq >= up_to_seq):
            continue
        rkind = rev.get('kind')
        raw_actor = rev.get('actor')
        ractor = raw_actor.strip() if isinstance(raw_actor, str) and raw_actor.strip() else None

        if rkind == 'critique':
            new_peer_critique = False
            for note in rev.get('notes') or []:
                if not isinstance(note, dict):
                    continue
                for cid in note.get('idea_ids') or []:
                    if cid not in existing_ideas:
                        continue
                    owner = card_owners.get(cid)
                    if ractor and ractor != owner:
                        peer_critics_by_idea[cid].add(ractor)
                        new_peer_critique = True
                        if owner:
                            pending_critics_by_owner.setdefault(owner, set()).add(ractor)
            if new_peer_critique:
                latest_selection_is_current = False
                latest_selection_is_independent = False

        elif rkind == 'revision_response':
            changed_state = False
            for dec in rev.get('decisions') or []:
                if not isinstance(dec, dict):
                    continue
                cid = dec.get('idea_id')
                action = dec.get('action')
                owner = card_owners.get(cid)
                if (
                    cid in existing_ideas
                    and action in ('retain', 'revise', 'withdraw')
                    and (not owner or not ractor or ractor == owner)
                ):
                    changed_state = True
                    if action == 'withdraw':
                        withdrawn_ideas.add(cid)
                        decided_version_by_idea[cid] = existing_ideas[cid].get('version')
                    elif cid not in withdrawn_ideas:
                        cov_ver = _decision_covered_version(dec, action)
                        if cov_ver is not None:
                            decided_version_by_idea[cid] = cov_ver
                        elif existing_ideas[cid].get('version') is None:
                            decided_version_by_idea[cid] = None
            if ractor:
                pending_set = pending_critics_by_owner.setdefault(ractor, set())
                for item in rev.get('responses') or []:
                    if not isinstance(item, dict):
                        continue
                    critic_name = item.get('critic')
                    resp_text = item.get('response')
                    if (
                        isinstance(critic_name, str)
                        and critic_name.strip()
                        and isinstance(resp_text, str)
                        and resp_text.strip()
                        and critic_name.strip() != ractor
                    ):
                        pending_set.discard(critic_name.strip())
            if changed_state:
                latest_selection_is_current = False
                latest_selection_is_independent = False

        elif rkind == 'selection':
            selection_reviews.append(rev)
            active_authors = _active_idea_authors(existing_ideas, ownership, card_owners, withdrawn_ideas)
            sel_ids = [row.get('idea_id') for row in (rev.get('selected') or []) if isinstance(row, dict)]
            picks_valid_active = bool(sel_ids) and all(cid in existing_ideas and cid not in withdrawn_ideas for cid in sel_ids)
            is_indep = bool(ractor and ractor not in active_authors)
            latest_selection_is_current = picks_valid_active
            latest_selection_is_independent = picks_valid_active and is_indep
            if is_indep:
                independent_selection_reviews.append(rev)

    # Check if latest selection also covers all surviving non-withdrawn cards / authors cleanly
    if latest_selection_is_current and selection_reviews:
        last_sel = selection_reviews[-1]
        active_ideas = {cid for cid in existing_ideas if cid not in withdrawn_ideas}
        sel_ids = [row.get('idea_id') for row in (last_sel.get('selected') or []) if isinstance(row, dict)]
        if not active_ideas or not all(cid in active_ideas for cid in sel_ids):
            latest_selection_is_current = False
            latest_selection_is_independent = False

    ideas_missing_peer_critique = sorted(cid for cid, critics in peer_critics_by_idea.items() if not critics)
    undecided_ideas = sorted(
        cid
        for cid, card in existing_ideas.items()
        if cid not in withdrawn_ideas
        and (cid not in decided_version_by_idea or decided_version_by_idea[cid] != card.get('version'))
    )
    missing_critic_responses = {
        owner: sorted(critics) for owner, critics in sorted(pending_critics_by_owner.items()) if critics
    }

    active_ideas_count = len(existing_ideas) - len(withdrawn_ideas)
    has_selection = bool(selection_reviews) and latest_selection_is_current
    has_independent_selection = latest_selection_is_current and latest_selection_is_independent
    complete = (
        active_ideas_count > 0
        and not ideas_missing_peer_critique
        and not undecided_ideas
        and not missing_critic_responses
        and has_selection
        and has_independent_selection
    )
    return {
        'complete': complete,
        'idea_count': len(existing_ideas),
        'active_ideas_count': active_ideas_count,
        'withdrawn_ideas_count': len(withdrawn_ideas),
        'author_actors': sorted(owned_ideas_by_actor),
        'critique_actors': sorted({c for s in peer_critics_by_idea.values() for c in s}),
        'selection_actors': sorted(
            {
                str(r.get('actor')).strip()
                for r in selection_reviews
                if isinstance(r.get('actor'), str) and r.get('actor').strip()
            }
        ),
        'owned_ideas_by_actor': owned_ideas_by_actor,
        'ideas_missing_peer_critique': ideas_missing_peer_critique,
        'undecided_ideas': undecided_ideas,
        'missing_critic_responses': missing_critic_responses,
        'has_selection': has_selection,
        'has_independent_selection': has_independent_selection,
    }


def validate_review(
    task_dir,
    review_or_id,
    *,
    require_web_crosscheck=False,
    require_insightpro_evidence=True,
    min_fetched_works=0,
    strict_collaboration=False,
    _enforce_ownership_only=False,
    _reviews_override=None,
    _meta=None,
    _ev=None,
):
    """Chronologically validate a critique, revision_response, or selection record."""
    store = TaskStore()
    tpath = Path(task_dir).resolve()
    meta = _meta or store.load_task(tpath)
    ev = _ev or extract_verified_evidence(tpath, expected_base_url=meta.get('api_base_url'), allowed_origins=expected_origins_for_task(meta))
    all_reviews = store.list_reviews(tpath) if _reviews_override is None else _reviews_override
    min_fetched_works = max(0, int(min_fetched_works or 0))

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
    actor_str = actor.strip() if isinstance(actor, str) and actor.strip() else None
    rev_seq = int(rev.get('seq')) if isinstance(rev.get('seq'), int) and not isinstance(rev.get('seq'), bool) else None
    if kind not in ('critique', 'revision_response', 'selection'):
        errors.append(_issue('L1', 'INVALID_REVIEW_KIND', f'Unsupported review kind: {kind!r}', 'kind'))
    if _is_empty(actor):
        errors.append(_issue('L1', 'MISSING_ACTOR', 'Review requires a non-empty actor identifier', 'actor'))

    existing_ideas = {c['idea_id']: c for c in store.list_ideas(tpath)}
    ownership = store.list_idea_ownership(tpath)
    card_owners = _resolve_card_owners(existing_ideas, ownership)
    is_multi = (meta.get('requested_mode') or meta.get('mode')) == 'native_multi'
    enforce_collab = is_multi or bool(strict_collaboration) or bool(_enforce_ownership_only)
    withdrawn_before = _chronological_state_before(store, tpath, all_reviews, up_to_seq=rev_seq, card_owners=card_owners)

    if kind == 'critique':
        notes = rev.get('notes')
        if not isinstance(notes, list) or not notes:
            errors.append(_issue('L1', 'MISSING_NOTES', 'critique requires a non-empty "notes" list', 'notes'))
        else:
            for idx, note in enumerate(notes, 1):
                if not isinstance(note, dict):
                    errors.append(_issue('L1', 'INVALID_NOTE', f'notes[{idx}] must be an object', f'notes[{idx}]'))
                    continue
                raw_target_actor = note.get('target_actor')
                target_actor = raw_target_actor.strip() if isinstance(raw_target_actor, str) and raw_target_actor.strip() else ''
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
                    for cid in ids:
                        owner = card_owners.get(cid)
                        if target_actor and owner and owner != target_actor:
                            errors.append(
                                _issue(
                                    'L1',
                                    'CRITIQUE_TARGET_MISMATCH',
                                    f'notes[{idx}] sets target_actor={target_actor!r} but {cid!r} belongs to {owner!r}.',
                                    f'notes[{idx}].target_actor',
                                )
                            )
                        if owner and actor_str and owner == actor_str:
                            target_list = errors if enforce_collab else warnings
                            target_list.append(
                                _issue(
                                    'L1',
                                    'SELF_CRITIQUE',
                                    f'Critique actor {actor_str!r} critiqued own idea {cid!r}; critique peers only.',
                                    f'notes[{idx}]',
                                )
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
        raw_responses = rev.get('responses')
        responded_critics = set()
        if raw_responses is not None:
            if not isinstance(raw_responses, list):
                errors.append(
                    _issue(
                        'L1',
                        'INVALID_RESPONSE_ITEM',
                        '"responses" must be a list of {"critic": ..., "response": ...} objects',
                        'responses',
                    )
                )
            else:
                for idx, item in enumerate(raw_responses, 1):
                    if not isinstance(item, dict):
                        errors.append(
                            _issue('L1', 'INVALID_RESPONSE_ITEM', f'responses[{idx}] must be an object', f'responses[{idx}]')
                        )
                        continue
                    critic = item.get('critic')
                    resp_text = item.get('response')
                    if not isinstance(critic, str) or not critic.strip() or _is_empty(resp_text):
                        errors.append(
                            _issue(
                                'L1',
                                'EMPTY_CRITIC_RESPONSE',
                                f'responses[{idx}] requires non-empty "critic" and "response"',
                                f'responses[{idx}]',
                            )
                        )
                        continue
                    critic_key = critic.strip()
                    if critic_key in responded_critics:
                        errors.append(
                            _issue(
                                'L1',
                                'DUPLICATE_CRITIC_RESPONSE',
                                f'Duplicate response entry for critic {critic_key!r}',
                                f'responses[{idx}].critic',
                            )
                        )
                    responded_critics.add(critic_key)
                    if actor_str and critic_key == actor_str:
                        target_list = errors if enforce_collab else warnings
                        target_list.append(
                            _issue(
                                'L1',
                                'SELF_RESPONSE',
                                f'revision_response actor {actor_str!r} responded to self as critic {critic_key!r}',
                                f'responses[{idx}].critic',
                            )
                        )

        pending_critics = set()
        decided_own_versions = {}
        if actor_str:
            for prev in all_reviews:
                if not isinstance(prev, dict):
                    continue
                p_seq = _safe_review_seq(prev)
                if rev_seq is not None and (p_seq is None or p_seq >= rev_seq):
                    continue
                p_kind = prev.get('kind')
                raw_p_actor = prev.get('actor')
                p_actor = raw_p_actor.strip() if isinstance(raw_p_actor, str) and raw_p_actor.strip() else None
                if p_kind == 'critique' and p_actor and p_actor != actor_str:
                    for note in prev.get('notes') or []:
                        if isinstance(note, dict) and any(card_owners.get(cid) == actor_str for cid in (note.get('idea_ids') or [])):
                            pending_critics.add(p_actor)
                elif p_kind == 'revision_response' and p_actor == actor_str:
                    for dec in prev.get('decisions') or []:
                        if isinstance(dec, dict) and isinstance(dec.get('idea_id'), str):
                            d_action = dec.get('action')
                            if d_action in ('retain', 'revise', 'withdraw'):
                                decided_own_versions[dec['idea_id']] = _decision_covered_version(dec, d_action)
                    for prev_item in prev.get('responses') or []:
                        if isinstance(prev_item, dict):
                            pc = prev_item.get('critic')
                            pr = prev_item.get('response')
                            if isinstance(pc, str) and pc.strip() and isinstance(pr, str) and pr.strip():
                                pending_critics.discard(pc.strip())

        missing_critics = sorted(pending_critics - responded_critics)
        if missing_critics:
            target_list = errors if strict_collaboration else warnings
            target_list.append(
                _issue(
                    'L1',
                    'MISSING_CRITIC_RESPONSES',
                    f'revision_response by {actor_str!r} is missing responses[] entries for critic(s): {missing_critics}',
                    'responses',
                )
            )

        decisions = rev.get('decisions')
        seen_dec = set()
        if not isinstance(decisions, list) or not decisions:
            errors.append(_issue('L1', 'MISSING_DECISIONS', 'revision_response requires non-empty "decisions"', 'decisions'))
        else:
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
                owner = card_owners.get(cid)
                if owner and actor_str and owner != actor_str:
                    target_list = errors if enforce_collab else warnings
                    target_list.append(
                        _issue(
                            'L1',
                            'DECISION_ACTOR_MISMATCH',
                            f'revision_response actor {actor_str!r} cannot finalize {cid!r} owned by {owner!r}.',
                            f'decisions[{idx}]',
                        )
                    )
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
                    if strict_collaboration and isinstance(target_ver, int) and not isinstance(target_ver, bool):
                        latest_ver = existing_ideas[cid].get('version')
                        if isinstance(latest_ver, int) and target_ver < latest_ver:
                            errors.append(
                                _issue(
                                    'L1',
                                    'STALE_TARGET_VERSION',
                                    f'"{action}" decision for {cid} targets superseded v{target_ver} while v{latest_ver} exists',
                                    f'decisions[{idx}].target_version',
                                )
                            )
                    if not owner or not actor_str or owner == actor_str:
                        decided_own_versions[cid] = (
                            target_ver if isinstance(target_ver, int) and not isinstance(target_ver, bool) else existing_ideas[cid].get('version')
                        )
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
                    if not owner or not actor_str or owner == actor_str:
                        decided_own_versions[cid] = (
                            res_ver if isinstance(res_ver, int) and not isinstance(res_ver, bool) else existing_ideas[cid].get('version')
                        )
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
                        min_fetched_works=min_fetched_works,
                    )
                    for sub_err in sub['errors']:
                        errors.append(
                            _issue(sub_err['layer'], sub_err['code'], f'revised {cid}: {sub_err["message"]}', f'decisions[{idx}]')
                        )
                    for sub_warn in sub['warnings']:
                        warnings.append(
                            _issue(sub_warn['layer'], sub_warn['code'], f'revised {cid}: {sub_warn["message"]}', f'decisions[{idx}]')
                        )
        if strict_collaboration and actor_str:
            owned_active = {cid for cid, owner in card_owners.items() if owner == actor_str and cid not in withdrawn_before}
            undecided_own = sorted(
                cid
                for cid in owned_active
                if cid not in seen_dec
                and (cid not in decided_own_versions or decided_own_versions[cid] != existing_ideas[cid].get('version'))
            )
            if undecided_own:
                errors.append(
                    _issue(
                        'L1',
                        'UNDECIDED_OWN_CARDS',
                        f'revision_response by {actor_str!r} left own card(s) undecided: {undecided_own}',
                        'decisions',
                    )
                )

    elif kind == 'selection':
        idea_authors = _active_idea_authors(existing_ideas, ownership, card_owners, withdrawn_before)
        if actor_str and actor_str in idea_authors:
            target_list = errors if enforce_collab else warnings
            target_list.append(
                _issue(
                    'L2',
                    'SELECTOR_NOT_INDEPENDENT',
                    f'Selection actor {actor_str!r} authored candidate card(s); use an independent selector actor.',
                    'actor',
                )
            )
        if strict_collaboration:
            cov_before = compute_collaboration_coverage(
                tpath,
                store=store,
                ideas=list(existing_ideas.values()),
                ownership=ownership,
                reviews=all_reviews,
                up_to_seq=rev_seq,
            )
            if cov_before['ideas_missing_peer_critique']:
                errors.append(
                    _issue(
                        'L1',
                        'MISSING_PEER_CRITIQUE',
                        f'Cannot finalize strict selection before peer critiques cover: {cov_before["ideas_missing_peer_critique"]}',
                        'selected',
                    )
                )
            if cov_before['undecided_ideas']:
                errors.append(
                    _issue(
                        'L1',
                        'UNDECIDED_OWN_CARDS',
                        f'Cannot finalize strict selection while cards lack revision decisions: {cov_before["undecided_ideas"]}',
                        'selected',
                    )
                )
            if cov_before['missing_critic_responses']:
                errors.append(
                    _issue(
                        'L1',
                        'MISSING_CRITIC_RESPONSES',
                        f'Cannot finalize strict selection before authors respond to critics: {cov_before["missing_critic_responses"]}',
                        'selected',
                    )
                )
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
        'evidence_generation': meta.get('evidence_generation', 1),
        'core_version': CORE_VERSION,
        'schema_version': SCHEMA_VERSION,
        'errors': errors,
        'warnings': warnings,
        'evidence_summary': ev['stats'],
        'scope_disclaimer': SCOPE_DISCLAIMER,
    }


class _ReviewCommitRejected(Exception):
    """Internal exception aborting review file creation when commit-time chronology checks fail."""

    def __init__(self, report):
        super().__init__('Review commit rejected by chronology check')
        self.report = report


def submit_review(
    task_dir,
    payload,
    *,
    review_id=None,
    actor=None,
    require_web_crosscheck=False,
    require_insightpro_evidence=True,
    min_fetched_works=0,
    strict_collaboration=False,
):
    """Validate a review BEFORE persisting; create immutable new card versions on accepted revisions."""
    store = TaskStore()
    tpath = Path(task_dir).resolve()
    meta = store.load_task(tpath)
    ev = extract_verified_evidence(tpath, expected_base_url=meta.get('api_base_url'), allowed_origins=expected_origins_for_task(meta))
    live_gen = meta.get('evidence_generation', 1)

    if not isinstance(payload, dict):
        rep = validate_review(tpath, payload, strict_collaboration=strict_collaboration, _meta=meta, _ev=ev)
        store.save_validation_report(tpath, rep, expected_generation=live_gen)
        return None, {'error': 'non_object_review'}, rep

    candidate = dict(payload)
    candidate.pop('seq', None)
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
        min_fetched_works=min_fetched_works,
        strict_collaboration=strict_collaboration,
        _meta=meta,
        _ev=ev,
    )
    if not pre_report['ok']:
        store.save_validation_report(tpath, pre_report, expected_generation=live_gen)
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
                    min_fetched_works=min_fetched_works,
                )
                dcopy['resulting_version'] = saved_card['version']
                dcopy['idea'] = saved_card
            updated_decs.append(dcopy)
        candidate['decisions'] = updated_decs

    def _pre_write_chronology(staged_payload, next_seq, existing_reviews):
        if strict_collaboration or staged_payload.get('kind') == 'selection':
            check_rev = dict(staged_payload)
            if not strict_collaboration:
                check_rev = staged_payload
            live_withdrawn = _chronological_state_before(store, tpath, existing_reviews, up_to_seq=next_seq)
            sel_ids = [
                row.get('idea_id')
                for row in (staged_payload.get('selected') or [])
                if isinstance(row, dict)
            ]
            if strict_collaboration or any(cid in live_withdrawn for cid in sel_ids):
                # Enforce pre-commit collaboration & chronology strictly against live locked reviews
                candidate_check = dict(check_rev)
                candidate_check.pop('seq', None)
                fail_rep = validate_review(
                    tpath,
                    candidate_check,
                    require_web_crosscheck=require_web_crosscheck,
                    require_insightpro_evidence=require_insightpro_evidence,
                    min_fetched_works=min_fetched_works,
                    strict_collaboration=strict_collaboration,
                    _reviews_override=existing_reviews,
                    _meta=meta,
                    _ev=ev,
                )
                if not fail_rep['ok']:
                    raise _ReviewCommitRejected(fail_rep)

    try:
        rev_path, saved_rev = store.save_review(
            tpath,
            candidate,
            review_id=review_id,
            actor=actor,
            pre_write_check=_pre_write_chronology,
        )
    except _ReviewCommitRejected as rejected:
        store.save_validation_report(tpath, rejected.report, expected_generation=live_gen)
        return None, candidate, rejected.report

    final_report = validate_review(
        tpath,
        saved_rev,
        require_web_crosscheck=require_web_crosscheck,
        require_insightpro_evidence=require_insightpro_evidence,
        min_fetched_works=min_fetched_works,
        strict_collaboration=strict_collaboration,
        _meta=meta,
        _ev=ev,
    )
    store.save_validation_report(tpath, final_report, expected_generation=live_gen)
    return rev_path, saved_rev, final_report


def _blueprint_evidence_supports_depth(rec, payload, src_obj, reading_depth, ev):
    """Check whether a verified ledger snapshot cited by a Blueprint supports its claimed `reading_depth`."""
    src_type = rec.get('source_type')
    claimed = _classify_claimed_depth(reading_depth)

    if is_search_snapshot_payload(src_type, payload):
        url_norm = normalize_url_for_match(src_obj.get('url')) if src_obj.get('url') else ''
        arx_base, arx_ver = parse_arxiv_id(src_obj.get('url'), url_only=True) if src_obj.get('url') else (None, None)
        doi = canonical_doi(src_obj.get('url')) if url_norm else None
        p_urls, p_arxiv, p_dois = extract_search_snapshot_papers(payload)
        matched_item = None
        if url_norm and url_norm in p_urls:
            matched_item = p_urls[url_norm]
        elif arx_base and arx_base in p_arxiv:
            for cap_ver, item in p_arxiv[arx_base]:
                if arxiv_versions_compatible(cap_ver, arx_ver):
                    matched_item = item
                    break
        elif doi and doi in p_dois:
            matched_item = p_dois[doi]
        if matched_item is not None:
            return _search_row_supports_depth(matched_item, reading_depth)
        if claimed in ('full_text', 'excerpt', 'structured_card'):
            return (
                False,
                f'Search snapshot {rec.get("evidence_id")} only contains index metadata/abstracts and cannot back reading_depth={reading_depth!r}.',
            )
        if claimed == 'abstract':
            rows = [r for r in (payload.get('papers') or []) if isinstance(r, dict)]
            if rows and not any(str(r.get('abstract') or r.get('description') or '').strip() for r in rows):
                return (
                    False,
                    f'Search snapshot {rec.get("evidence_id")} lacks abstracts and cannot back reading_depth={reading_depth!r}.',
                )
        return True, None

    if src_type == 'insightpro_api':
        if claimed == 'full_text':
            return (
                False,
                f'InsightPro API snapshot {rec.get("evidence_id")} does not contain full paper text and cannot back reading_depth={reading_depth!r}.',
            )
        if isinstance(payload, dict):
            from ..evidence.ledger import _visit_api_payload

            e_map, p_map, a_map = {}, {}, {}
            _visit_api_payload(payload, e_map, p_map, a_map)
            if p_map:
                url_str = str(src_obj.get('url') or '').strip()
                pid_match = re.search(r'/api/v1/papers/([0-9]{1,20})', url_str)
                p_node = None
                if pid_match and pid_match.group(1) in p_map:
                    p_node = p_map[pid_match.group(1)]
                else:
                    src_arx = canonical_arxiv_id(url_str, url_only=True) if url_str else None
                    if src_arx and src_arx in a_map:
                        p_node = a_map[src_arx]
                    elif len(p_map) == 1 and not e_map:
                        p_node = next(iter(p_map.values()))
                if p_node is not None:
                    return _api_paper_supports_depth(p_node, reading_depth)
                if claimed in ('structured_card', 'excerpt') and all(
                    p.get('source_card_available') is False for p in p_map.values()
                ):
                    return (
                        False,
                        f'InsightPro API snapshot {rec.get("evidence_id")} contains only metadata-only papers and cannot back reading_depth={reading_depth!r}.',
                    )
                if claimed == 'abstract' and not any(str(p.get('abstract') or '').strip() for p in p_map.values()):
                    return (
                        False,
                        f'InsightPro API snapshot {rec.get("evidence_id")} lacks abstracts and cannot back reading_depth={reading_depth!r}.',
                    )
                return True, None
            if claimed == 'excerpt':
                return (
                    False,
                    f'InsightPro API entry/domain snapshot {rec.get("evidence_id")} contains structured entries, not paper excerpts, and cannot back reading_depth={reading_depth!r}.',
                )
        return True, None

    if src_type in ('paper', 'web', 'arxiv'):
        p_meta = None
        if ev and _is_kb_fetch_record(rec, payload):
            kb_pid = _extract_api_paper_from_url(rec.get('url'), [rec.get('url')])
            if kb_pid is None and isinstance(payload, dict) and payload.get('paper_id') is not None:
                kb_pid = str(payload.get('paper_id'))
            p_meta = ev['papers_by_id'].get(kb_pid) if kb_pid else None
            if p_meta is None:
                return (
                    False,
                    f'Local KB paper fetch {rec.get("evidence_id")} lacks captured InsightPro paper record for verification.',
                )
        src_url_norm = normalize_url_for_match(src_obj.get('url')) if isinstance(src_obj, dict) and src_obj.get('url') else None
        if src_url_norm:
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
            src_arx = canonical_arxiv_id(src_obj.get('url'), url_only=True)
            src_doi = canonical_doi(src_obj.get('url'))
            url_ok = (
                src_url_norm in rec_urls
                or (src_arx and any(canonical_arxiv_id(ru, url_only=True) == src_arx for ru in rec_urls))
                or (src_doi and any(canonical_doi(ru) == src_doi for ru in rec_urls))
            )
            if not url_ok:
                return (
                    False,
                    f'Source URL {src_obj.get("url")!r} does not match cited evidence {rec.get("evidence_id")}.',
                )
        return _direct_fetch_supports_depth(rec, payload, reading_depth, paper_meta=p_meta, ev=ev)

    if src_type in ('full_context', 'local_note'):
        if claimed in ('full_text', 'excerpt'):
            return (
                False,
                f'{src_type} record {rec.get("evidence_id")} cannot back reading_depth={reading_depth!r}.',
            )
        return True, None

    return False, f'Unsupported evidence source_type={src_type!r} on {rec.get("evidence_id")}'


def _classify_blueprint_path(rp, target_p, ev):
    """Classify task-relative `sources[].path` via strict artifact allowlist -> `(verified_artifact, max_depth)`."""
    parts = rp.parts
    if len(parts) == 3 and parts[0] == 'ideas' and (parts[2] == 'latest.json' or re.fullmatch(r'v\d{3,}\.json', parts[2])):
        try:
            validate_identifier(parts[1], 'idea_id')
            data = read_json(target_p, default=None)
            if isinstance(data, dict) and data.get('idea_id') == parts[1]:
                return True, 'structured_card'
        except ValueError:
            pass
    if len(parts) == 2 and parts[0] == 'reviews' and parts[1].endswith('.json'):
        stem = parts[1][:-5]
        try:
            validate_identifier(stem, 'review_id')
            data = read_json(target_p, default=None)
            if isinstance(data, dict) and data.get('review_id') == stem:
                return True, 'structured_card'
        except ValueError:
            pass
    if parts == ('evidence', 'full_domain_context.jsonl'):
        return bool(ev and ev.get('verified_full_context_ids')), 'structured_card'
    return False, 'abstract'


def validate_blueprint_payload(
    bp,
    *,
    task_id='standalone',
    task_meta=None,
    ev=None,
    target_label='blueprint',
    update_store_status=False,
    task_dir=None,
):
    """Run L1 (schema/structure), L2 (frozen card binding, source paths & evidence depth), and L3 status checks on a Research Blueprint."""
    errors = []
    warnings = []
    task_meta = task_meta or {}
    logging_enabled = bool(task_meta.get('logging_enabled', False)) if task_meta else False

    if not isinstance(bp, dict):
        errors.append(_issue('L1', 'INVALID_BLUEPRINT_TYPE', 'Research Blueprint must be a JSON object'))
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
            'evidence_summary': {},
            'scope_disclaimer': SCOPE_DISCLAIMER,
        }

    # --- Layer 1: Schema, Sections & References ---
    schema_issues = validate_schema(bp, 'blueprint')
    for code, msg, path in schema_issues:
        errors.append(_issue('L1', code, msg, path))

    if redact_value(bp) != bp:
        errors.append(_issue('L1', 'UNREDACTED_SECRET', 'Blueprint payload contains credential-like secrets', ''))

    sections = bp.get('sections')
    if isinstance(sections, list):
        int_nums = [
            s.get('number')
            for s in sections
            if isinstance(s, dict) and isinstance(s.get('number'), int) and not isinstance(s.get('number'), bool)
        ]
        if len(sections) != 9 or len(int_nums) != 9 or set(int_nums) != set(range(1, 10)):
            errors.append(
                _issue(
                    'L1',
                    'INVALID_BLUEPRINT_SECTIONS',
                    'Blueprint sections must contain exactly 9 entries numbered 1 through 9 without duplicates.',
                    'sections',
                )
            )
        for idx, sec in enumerate(sections, 1):
            if not isinstance(sec, dict):
                continue
            content = sec.get('content')
            if not isinstance(content, str) or len(content.strip()) < 80:
                errors.append(
                    _issue(
                        'L1',
                        'INCOMPLETE_BLUEPRINT_SECTION',
                        f'sections[{idx}] (number={sec.get("number")}) must contain at least 80 non-whitespace characters.',
                        f'sections[{idx}].content',
                    )
                )

    mech_status = bp.get('core_mechanism_status')
    if mech_status not in ('preserved', 'uncertain', 'needs_revision'):
        errors.append(
            _issue(
                'L1',
                'INVALID_MECHANISM_STATUS',
                f'core_mechanism_status must be preserved, uncertain, or needs_revision (got {mech_status!r}).',
                'core_mechanism_status',
            )
        )

    sources = bp.get('sources')
    if isinstance(sources, list):
        for idx, src in enumerate(sources, 1):
            if not isinstance(src, dict):
                continue
            if _is_empty(src.get('reading_depth')) or _is_empty(src.get('used_for')):
                errors.append(
                    _issue(
                        'L1',
                        'INCOMPLETE_BLUEPRINT_SOURCE',
                        f'sources[{idx}] requires non-empty reading_depth and used_for.',
                        f'sources[{idx}]',
                    )
                )
            if _is_empty(src.get('evidence_id')) and _is_empty(src.get('path')):
                errors.append(
                    _issue(
                        'L1',
                        'MISSING_SOURCE_REFERENCE',
                        f'sources[{idx}] must cite a task evidence_id or relative task path.',
                        f'sources[{idx}]',
                    )
                )

    # --- Layer 2: Frozen Source Card Binding, Source Paths & Evidence Integrity ---
    source_idea_id = bp.get('source_idea_id')
    source_version = bp.get('source_version')
    source_card_vstatus = 'unverified'
    verified_sources = 0
    unverified_sources = []

    if ev is None or task_dir is None:
        warnings.append(
            _issue(
                'L2',
                'STANDALONE_VALIDATION',
                'Blueprint validated without a task workspace; source card binding and evidence hashes could not be verified.',
            )
        )
    else:
        tpath = Path(task_dir).resolve()
        store = TaskStore()
        for err in ev['integrity_errors']:
            errors.append(_issue('L2', 'EVIDENCE_INTEGRITY_FAILURE', err, 'evidence'))

        if (
            isinstance(source_idea_id, str)
            and source_idea_id.strip()
            and isinstance(source_version, int)
            and not isinstance(source_version, bool)
            and source_version >= 1
        ):
            try:
                source_card = store.load_idea(tpath, source_idea_id, version=source_version)
            except (FileNotFoundError, ValueError) as exc:
                errors.append(
                    _issue(
                        'L2',
                        'MISSING_SOURCE_CARD',
                        f'Source card {source_idea_id!r}@v{source_version} not found: {exc}',
                        'source_idea_id',
                    )
                )
                source_card = None

            if source_card is not None:
                actual_src_sha = content_digest(canonical_idea_content(source_card))
                bp_src_sha = bp.get('source_content_sha256')
                if not bp_src_sha:
                    msg = f'Blueprint lacks source_content_sha256 binding for frozen {source_idea_id}@v{source_version}.'
                    if update_store_status or bp.get('version') is not None:
                        errors.append(_issue('L2', 'MISSING_SOURCE_CONTENT_SHA256', msg, 'source_content_sha256'))
                    else:
                        warnings.append(_issue('L2', 'MISSING_SOURCE_CONTENT_SHA256', msg, 'source_content_sha256'))
                elif bp_src_sha != actual_src_sha:
                    errors.append(
                        _issue(
                            'L2',
                            'SOURCE_CARD_HASH_MISMATCH',
                            f'blueprint source_content_sha256 ({bp_src_sha}) does not match frozen {source_idea_id}@v{source_version} ({actual_src_sha}).',
                            'source_content_sha256',
                        )
                    )
                if source_card.get('content_sha256') and source_card['content_sha256'] != actual_src_sha:
                    errors.append(
                        _issue(
                            'L2',
                            'SOURCE_CARD_HASH_MISMATCH',
                            f'Frozen {source_idea_id}@v{source_version} content digest failed self-consistency check.',
                            'source_version',
                        )
                    )

                withdrawn_all = _chronological_state_before(store, tpath, store.list_reviews(tpath), up_to_seq=None)
                if source_idea_id in withdrawn_all:
                    errors.append(
                        _issue(
                            'L2',
                            'SOURCE_CARD_WITHDRAWN',
                            f'Source idea {source_idea_id!r} was withdrawn in task reviews and cannot back an active Blueprint.',
                            'source_idea_id',
                        )
                    )

                live_gen = task_meta.get('evidence_generation', 1)
                src_binding = store.load_idea_validation_binding(
                    tpath, source_idea_id, source_version, evidence_generation=live_gen
                )
                if src_binding and src_binding.get('content_sha256') == actual_src_sha:
                    source_card_vstatus = src_binding.get('verification_status', 'unverified')
                else:
                    try:
                        latest_src = store.load_idea(tpath, source_idea_id)
                    except (FileNotFoundError, ValueError):
                        latest_src = None
                    if (
                        isinstance(latest_src, dict)
                        and latest_src.get('version') == source_version
                        and content_digest(canonical_idea_content(latest_src)) == actual_src_sha
                        and logging_enabled
                    ):
                        lb = latest_src.get('validation_binding')
                        if (
                            isinstance(lb, dict)
                            and lb.get('version') == source_version
                            and lb.get('content_sha256') == actual_src_sha
                            and lb.get('evidence_generation') == live_gen
                        ):
                            source_card_vstatus = lb.get('verification_status', 'unverified')

                if source_card_vstatus != 'verified':
                    warnings.append(
                        _issue(
                            'L2',
                            'SOURCE_CARD_NOT_VERIFIED',
                            f'Source card {source_idea_id}@v{source_version} has verification_status={source_card_vstatus!r} (expected "verified").',
                            'source_version',
                        )
                    )

        if isinstance(sources, list):
            for idx, src in enumerate(sources, 1):
                if not isinstance(src, dict):
                    continue
                raw_path = str(src.get('path') or '').strip()
                ev_id = str(src.get('evidence_id') or '').strip()
                rdepth = src.get('reading_depth')
                path_ok = False
                is_verified_artifact = False

                if raw_path:
                    rp = Path(raw_path)
                    if rp.is_absolute() or '..' in rp.parts:
                        errors.append(
                            _issue(
                                'L2',
                                'INVALID_SOURCE_PATH',
                                f'sources[{idx}].path {raw_path!r} must be a relative path inside the task directory.',
                                f'sources[{idx}].path',
                            )
                        )
                    else:
                        try:
                            target_p = ensure_within(tpath / rp, tpath, check_symlinks=True)
                            if not target_p.is_file():
                                raise FileNotFoundError(f'Missing file: {raw_path}')
                            is_verified_artifact, max_path_depth = _classify_blueprint_path(rp, target_p, ev)
                            if not ev_id:
                                claimed = _classify_claimed_depth(rdepth)
                                if _DEPTH_RANK.get(claimed, 6) > _DEPTH_RANK[max_path_depth]:
                                    errors.append(
                                        _issue(
                                            'L2',
                                            'EVIDENCE_DEPTH_MISMATCH',
                                            f'sources[{idx}] points to task file {raw_path!r} (max supported tier: {max_path_depth}) and cannot back reading_depth={rdepth!r}.',
                                            f'sources[{idx}].reading_depth',
                                        )
                                    )
                                else:
                                    path_ok = True
                            else:
                                path_ok = True
                        except (OSError, ValueError) as exc:
                            errors.append(
                                _issue(
                                    'L2',
                                    'INVALID_SOURCE_PATH',
                                    f'sources[{idx}].path {raw_path!r} invalid or missing: {exc}',
                                    f'sources[{idx}].path',
                                )
                            )

                if ev_id:
                    if not logging_enabled:
                        unverified_sources.append(ev_id)
                    elif ev_id in ev['verified_records_by_id']:
                        rec = ev['verified_records_by_id'][ev_id]
                        payload = ev['verified_payloads_by_id'].get(ev_id)
                        ok_d, err_d = _blueprint_evidence_supports_depth(rec, payload, src, rdepth, ev)
                        if not ok_d:
                            errors.append(_issue('L2', 'EVIDENCE_DEPTH_MISMATCH', err_d, f'sources[{idx}].reading_depth'))
                        elif not raw_path or path_ok:
                            if rec.get('source_type') == 'local_note':
                                unverified_sources.append(ev_id)
                            else:
                                verified_sources += 1
                    elif ev_id in ev['records_by_id']:
                        unverified_sources.append(ev_id)
                    else:
                        errors.append(
                            _issue(
                                'L2',
                                'UNKNOWN_EVIDENCE_ID',
                                f'sources[{idx}].evidence_id "{ev_id}" not found in task ledger.',
                                f'sources[{idx}].evidence_id',
                            )
                        )
                elif path_ok and logging_enabled and is_verified_artifact:
                    verified_sources += 1
                elif path_ok:
                    unverified_sources.append(raw_path)

        if not logging_enabled:
            warnings.append(
                _issue(
                    'L2',
                    'LOGGING_DISABLED',
                    'Task evidence logging is disabled or cleared; blueprint sources cannot be hash-verified.',
                    'evidence',
                )
            )
        elif unverified_sources:
            warnings.append(
                _issue(
                    'L2',
                    'UNVERIFIED_BLUEPRINT_SOURCES',
                    f'{len(unverified_sources)} blueprint source(s) lack verified captured evidence snapshots: '
                    + '; '.join(unverified_sources[:5]),
                    'sources',
                )
            )

        if ev['api_failures'] or ev['web_failures']:
            warnings.append(
                _issue(
                    'L2',
                    'UPSTREAM_RETRIEVAL_FAILURES',
                    f'Recorded retrieval failures ({len(ev["api_failures"])} API, {len(ev["web_failures"])} web).',
                    'evidence',
                )
            )

    if mech_status == 'needs_revision':
        warnings.append(
            _issue(
                'L2',
                'BLUEPRINT_NEEDS_REVISION',
                'Blueprint flags core_mechanism_status="needs_revision"; return to ideation to revise the source card.',
                'core_mechanism_status',
            )
        )
    elif mech_status == 'uncertain':
        warnings.append(
            _issue(
                'L2',
                'BLUEPRINT_MECHANISM_UNCERTAIN',
                'Blueprint flags core_mechanism_status="uncertain"; resolve remaining mechanistic gaps.',
                'core_mechanism_status',
            )
        )

    # --- Layer 3: Blueprint Status Synthesis ---
    if errors:
        ok, status, vstatus = False, 'fail', 'unverified'
    elif ev is None or not logging_enabled or ev['stats']['total_records'] == 0:
        ok, status, vstatus = True, 'warn', 'unverified'
    elif (
        source_card_vstatus == 'verified'
        and isinstance(sources, list)
        and verified_sources == len(sources)
        and mech_status == 'preserved'
        and not unverified_sources
        and not warnings
    ):
        ok, status, vstatus = True, 'pass', 'verified'
    else:
        ok, status, vstatus = True, 'warn' if warnings else 'pass', 'partial'

    checked_at = utc_now()
    content_sha = content_digest(canonical_blueprint_content(bp))
    binding = {
        'blueprint_id': bp.get('blueprint_id'),
        'version': bp.get('version'),
        'content_sha256': content_sha,
        'source_idea_id': source_idea_id,
        'source_version': source_version,
        'source_content_sha256': bp.get('source_content_sha256'),
        'evidence_generation': task_meta.get('evidence_generation', 1),
        'verification_status': vstatus,
        'checked_at': checked_at,
    }

    if update_store_status and task_dir and isinstance(bp.get('blueprint_id'), str):
        TaskStore().update_blueprint_status(
            task_dir,
            bp['blueprint_id'],
            vstatus,
            expected_version=bp.get('version'),
            expected_content_sha256=content_sha,
            validation_binding=binding,
            expected_generation=task_meta.get('evidence_generation', 1),
        )

    return {
        'ok': ok,
        'status': status,
        'verification_status': vstatus,
        'task_id': task_id,
        'target': target_label,
        'checked_at': checked_at,
        'evidence_generation': task_meta.get('evidence_generation', 1),
        'core_version': CORE_VERSION,
        'schema_version': SCHEMA_VERSION,
        'binding': binding,
        'checks': {
            'schema_valid': not schema_issues,
            'source_card_verified': source_card_vstatus == 'verified',
            'sources_verified': isinstance(sources, list) and verified_sources == len(sources),
            'core_mechanism_preserved': mech_status == 'preserved',
        },
        'errors': errors,
        'warnings': warnings,
        'evidence_summary': {
            'logging_enabled': logging_enabled,
            'source_card_status': source_card_vstatus,
            'verified_sources': verified_sources,
            'unverified_sources': len(unverified_sources),
            'ledger_stats': ev['stats'] if ev else {},
        },
        'scope_disclaimer': SCOPE_DISCLAIMER,
    }


def validate_blueprint(task_dir, blueprint_id_or_payload, *, version=None, update_store_status=True):
    """Validate a Research Blueprint (by blueprint_id in `task_dir` or direct dict) across L1/L2/L3."""
    if task_dir is None:
        if not isinstance(blueprint_id_or_payload, dict):
            raise ValueError('Standalone blueprint validation without task_dir requires a loaded dict payload')
        return validate_blueprint_payload(blueprint_id_or_payload, task_id='standalone')

    store = TaskStore()
    tpath = Path(task_dir).resolve()
    meta = store.load_task(tpath)
    ev = extract_verified_evidence(tpath, expected_base_url=meta.get('api_base_url'), allowed_origins=expected_origins_for_task(meta))

    if isinstance(blueprint_id_or_payload, dict):
        bp = blueprint_id_or_payload
        label = bp.get('blueprint_id') or 'blueprint-file'
        should_update = False
    else:
        bp = store.load_blueprint(tpath, blueprint_id_or_payload, version=version)
        label = f'{bp["blueprint_id"]}@v{bp.get("version", "?")}'
        should_update = update_store_status

    return validate_blueprint_payload(
        bp,
        task_id=meta['task_id'],
        task_meta=meta,
        ev=ev,
        target_label=label,
        update_store_status=should_update,
        task_dir=tpath,
    )


def submit_blueprint(
    task_dir,
    payload,
    *,
    blueprint_id=None,
    source_idea_id=None,
    source_version=None,
    actor='main',
    parent_version=None,
):
    """Validate a Research Blueprint BEFORE persisting; bind frozen source Idea Card and save immutably if valid."""
    store = TaskStore()
    tpath = Path(task_dir).resolve()
    meta = store.load_task(tpath)
    ev = extract_verified_evidence(tpath, expected_base_url=meta.get('api_base_url'), allowed_origins=expected_origins_for_task(meta))
    live_gen = meta.get('evidence_generation', 1)

    if not isinstance(payload, dict):
        rep = validate_blueprint_payload(payload, task_id=meta['task_id'], task_meta=meta, ev=ev)
        store.save_validation_report(tpath, rep, expected_generation=live_gen)
        return None, {'error': 'non_object_blueprint'}, rep

    if parent_version is not None and (
        isinstance(parent_version, bool) or not isinstance(parent_version, int) or parent_version < 1
    ):
        raise ValueError(f'Invalid parent_version: {parent_version!r}')

    candidate = dict(payload)
    if source_idea_id is not None:
        if candidate.get('source_idea_id') and candidate['source_idea_id'] != source_idea_id:
            raise ValueError(
                f'Explicit source_idea_id {source_idea_id!r} contradicts blueprint.source_idea_id {candidate["source_idea_id"]!r}'
            )
        candidate['source_idea_id'] = source_idea_id
    if source_version is not None:
        if isinstance(source_version, bool) or not isinstance(source_version, int) or source_version < 1:
            raise ValueError(f'Invalid explicit source_version: {source_version!r}')
        if candidate.get('source_version') is not None and candidate['source_version'] != source_version:
            raise ValueError(
                f'Explicit source_version={source_version} contradicts blueprint.source_version={candidate["source_version"]}'
            )
        candidate['source_version'] = source_version
    if blueprint_id is not None:
        clean_bp = validate_identifier(blueprint_id, 'blueprint_id')
        candidate['blueprint_id'] = clean_bp

    src_id_cand = candidate.get('source_idea_id')
    if isinstance(src_id_cand, str) and src_id_cand.strip():
        try:
            _, res_sv, actual_src_sha, _ = store.resolve_blueprint_source(
                tpath,
                candidate,
                source_idea_id=source_idea_id,
                source_version=source_version,
            )
            candidate['source_version'] = res_sv
            candidate.setdefault('source_content_sha256', actual_src_sha)
        except (FileNotFoundError, ValueError):
            pass

    pre_report = validate_blueprint_payload(
        candidate,
        task_id=meta['task_id'],
        task_meta=meta,
        ev=ev,
        target_label=candidate.get('blueprint_id') or 'blueprint-draft',
        update_store_status=False,
        task_dir=tpath,
    )
    if not pre_report['ok']:
        store.save_validation_report(tpath, pre_report, expected_generation=live_gen)
        return None, candidate, pre_report

    ver_path, saved = store.save_blueprint(
        tpath,
        candidate,
        blueprint_id=blueprint_id,
        source_idea_id=source_idea_id,
        source_version=source_version,
        actor=actor,
        parent_version=parent_version,
    )
    final_report = validate_blueprint(tpath, saved['blueprint_id'], version=saved['version'], update_store_status=True)
    store.save_validation_report(tpath, final_report, expected_generation=live_gen)
    return ver_path, saved, final_report


def validate_task(
    task_dir,
    *,
    require_web_crosscheck=False,
    require_insightpro_evidence=True,
    min_fetched_works=0,
    strict_collaboration=False,
):
    """Validate an entire task directory (ledger + all latest ideas, reviews, and blueprints)."""
    store = TaskStore()
    tpath = Path(task_dir).resolve()
    meta = store.load_task(tpath)
    ev = extract_verified_evidence(tpath, expected_base_url=meta.get('api_base_url'), allowed_origins=expected_origins_for_task(meta))

    ideas = store.list_ideas(tpath)
    ownership = store.list_idea_ownership(tpath)
    reviews = store.list_reviews(tpath)
    blueprints = store.list_blueprints(tpath)
    errors = []
    warnings = []
    idea_reports = {}
    review_reports = {}
    blueprint_reports = {}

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
            min_fetched_works=min_fetched_works,
            update_store_status=True,
            task_dir=tpath,
        )
        idea_reports[card['idea_id']] = rep
        errors.extend(rep['errors'])
        warnings.extend(rep['warnings'])

    latest_sel_id = next((r.get('review_id') for r in reversed(reviews) if isinstance(r, dict) and r.get('kind') == 'selection'), None)
    for rev in reviews:
        rep = validate_review(
            tpath,
            rev,
            require_web_crosscheck=require_web_crosscheck,
            require_insightpro_evidence=require_insightpro_evidence,
            min_fetched_works=min_fetched_works,
            strict_collaboration=(bool(strict_collaboration) and rev.get('kind') == 'selection' and rev.get('review_id') == latest_sel_id),
            _enforce_ownership_only=strict_collaboration,
            _meta=meta,
            _ev=ev,
        )
        review_reports[rev['review_id']] = rep
        errors.extend(rep['errors'])
        warnings.extend(rep['warnings'])

    cov = compute_collaboration_coverage(
        tpath,
        store=store,
        ideas=ideas,
        ownership=ownership,
        reviews=reviews,
    )
    if strict_collaboration:
        existing_codes = {e['code'] for e in errors}
        if cov['ideas_missing_peer_critique'] and 'MISSING_PEER_CRITIQUE' not in existing_codes:
            errors.append(
                _issue(
                    'L1',
                    'MISSING_PEER_CRITIQUE',
                    f'Strict collaboration requires peer critique on every card; missing: {cov["ideas_missing_peer_critique"]}',
                    'reviews',
                )
            )
        if cov['undecided_ideas'] and 'UNDECIDED_OWN_CARDS' not in existing_codes:
            errors.append(
                _issue(
                    'L1',
                    'UNDECIDED_OWN_CARDS',
                    f'Strict collaboration requires retain/revise/withdraw decisions on every card; undecided: {cov["undecided_ideas"]}',
                    'reviews',
                )
            )
        if cov['missing_critic_responses'] and 'MISSING_CRITIC_RESPONSES' not in existing_codes:
            errors.append(
                _issue(
                    'L1',
                    'MISSING_CRITIC_RESPONSES',
                    f'Strict collaboration requires point-by-point critic responses; missing: {cov["missing_critic_responses"]}',
                    'reviews',
                )
            )
        if not cov['has_selection']:
            errors.append(
                _issue(
                    'L1',
                    'MISSING_SELECTION',
                    'Strict collaboration requires an independent final selection review',
                    'reviews',
                )
            )
        elif not cov['has_independent_selection'] and 'SELECTOR_NOT_INDEPENDENT' not in existing_codes:
            errors.append(
                _issue(
                    'L2',
                    'SELECTOR_NOT_INDEPENDENT',
                    'Strict collaboration requires at least one selection review by an independent selector actor',
                    'reviews',
                )
            )

    for bp in blueprints:
        rep = validate_blueprint_payload(
            bp,
            task_id=meta['task_id'],
            task_meta=meta,
            ev=ev,
            target_label=f'{bp["blueprint_id"]}@v{bp.get("version", "?")}',
            update_store_status=True,
            task_dir=tpath,
        )
        blueprint_reports[bp['blueprint_id']] = rep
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
        statuses = [r['verification_status'] for r in idea_reports.values()] + [
            r['verification_status'] for r in blueprint_reports.values()
        ]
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
        'evidence_generation': meta.get('evidence_generation', 1),
        'core_version': CORE_VERSION,
        'schema_version': SCHEMA_VERSION,
        'errors': errors,
        'warnings': warnings,
        'evidence_summary': ev['stats'],
        'collaboration_coverage': cov,
        'ideas': {k: {'status': v['status'], 'verification_status': v['verification_status']} for k, v in idea_reports.items()},
        'reviews': {k: {'status': v['status'], 'verification_status': v['verification_status']} for k, v in review_reports.items()},
        'blueprints': {
            k: {'status': v['status'], 'verification_status': v['verification_status']} for k, v in blueprint_reports.items()
        },
        'scope_disclaimer': SCOPE_DISCLAIMER,
    }
    store.save_validation_report(tpath, report, name='latest-task', expected_generation=meta.get('evidence_generation', 1))
    return report
