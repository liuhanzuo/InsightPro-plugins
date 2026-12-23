"""Multi-process safe paper ingestion, TeX/PDF/sidecar pairing, and section-aware token budgeting."""
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
import json
import os
from pathlib import Path
import re
import sys

from ..evidence.ledger import canonical_arxiv_id, canonical_doi
from ..utils import atomic_write_json, ensure_within, read_json, redact_secrets, sha256_bytes, sha256_file
from . import mint_local_paper_id
from .latex import UnsafeArchiveError, parse_bibtex_entries, parse_latex_source
from .pdf import extract_pdf_text_file, sniff_pdf_metadata
from .tokenize import extract_acronym_pairs, strip_invisible_unicode

DEFAULT_PAPER_TOKEN_BUDGET = 4800
CHARS_PER_TOKEN = 4
MAX_FULL_TEXT_CHARS = 4_000_000

_TEX_ARCHIVE_SUFFIXES = ('.tar.gz', '.tgz', '.tar.bz2', '.tar.xz', '.tar', '.zip', '.gz')
_PDF_HEADING_RE = re.compile(
    r'^(?:\d+(?:\.\d+){0,2}|[IVXLC]+)?\s*\.?\s*(Abstract|Introduction|Background|Preliminaries|Related\s+Work|'
    r'Problem\s+(?:Formulation|Definition|Setup)|Method(?:ology)?|Proposed\s+(?:Method|Framework|Approach)|'
    r'Framework|Approach|Model|Algorithm|Architecture|Experiments?|Evaluation|Experimental\s+Setup|'
    r'Results(?:\s+and\s+Discussion)?|Ablation(?:\s+Study)?|Analysis|Discussion|Limitations?|'
    r'Conclusion(?:s)?(?:\s+and\s+Future\s+Work)?|Future\s+Work|References|Bibliography|Acknowledgments?|Appendix)\s*[:.]?$',
    re.I,
)
_CONTRAST_RE = re.compile(
    r'\b(however|unlike|whereas|limitation|drawback|insufficient|bottleneck|fail|cannot|struggle|restrict|contrast|prior work|existing methods?)\b',
    re.I,
)


def _norm_title(title):
    return re.sub(r'[^a-z0-9]', '', str(title or '').lower())


def _is_tex_archive_name(name):
    low = name.lower()
    return any(low.endswith(suf) for suf in _TEX_ARCHIVE_SUFFIXES)


def _stem_key(path):
    name = path.name
    low = name.lower()
    for suf in _TEX_ARCHIVE_SUFFIXES + ('.pdf', '.tex', '.ltx', '.md', '.txt'):
        if low.endswith(suf):
            return name[: -len(suf)].lower()
    return path.stem.lower()


def _dir_looks_like_single_tex_paper(dir_path):
    """Return True if `dir_path` holds exactly one paper's TeX entrypoint and no sibling paper files."""
    documentclass_count = 0
    for child in sorted(dir_path.iterdir()):
        if child.is_symlink() or not child.is_file():
            continue
        low = child.name.lower()
        suffix = child.suffix.lower()
        if suffix == '.pdf' or _is_tex_archive_name(child.name):
            return False
        if suffix in ('.txt', '.md'):
            stem = child.stem.lower()
            if not stem.startswith(('readme', '00readme', 'license')):
                return False
        if suffix in ('.tex', '.ltx'):
            try:
                head = child.read_bytes()[:8192].decode('utf-8', errors='replace')
            except OSError:
                continue
            if '\\documentclass' in head or '\\begin{document}' in head:
                documentclass_count += 1
                if documentclass_count > 1:
                    return False
    if documentclass_count != 1:
        return False
    for sub in sorted(dir_path.iterdir()):
        if sub.is_dir() and not sub.is_symlink():
            for droot, dnames, fnames in os.walk(sub, followlinks=False):
                dnames[:] = [d for d in dnames if not (Path(droot) / d).is_symlink()]
                for fn in fnames:
                    nested = Path(droot) / fn
                    if nested.is_symlink():
                        continue
                    if _is_tex_archive_name(nested.name):
                        return False
                    if nested.suffix.lower() in ('.tex', '.ltx'):
                        try:
                            nhead = nested.read_bytes()[:4096].decode('utf-8', errors='replace')
                            if '\\documentclass' in nhead:
                                return False
                        except OSError:
                            pass
    return True


def discover_inputs(inputs):
    """Discover PDFs, TeX files/archives/dirs, markdown/text docs, and `.bib`/`.jsonl` sidecars safely."""
    pdfs = []
    tex_sources = []
    text_docs = []
    sidecars = []
    seen = set()

    def _visit(path_obj):
        if os.path.islink(path_obj):
            return
        resolved = path_obj.resolve()
        if resolved in seen:
            return
        if resolved.is_file():
            seen.add(resolved)
            low = resolved.name.lower()
            if low.endswith('.pdf'):
                pdfs.append(resolved)
            elif low.endswith(('.tex', '.ltx')) or _is_tex_archive_name(low):
                tex_sources.append(resolved)
            elif low.endswith(('.md', '.txt')):
                text_docs.append(resolved)
            elif low.endswith(('.bib', '.jsonl')):
                sidecars.append(resolved)
            return
        if not resolved.is_dir():
            return
        seen.add(resolved)
        ensure_within(resolved, resolved, check_symlinks=True)
        if _dir_looks_like_single_tex_paper(resolved):
            tex_sources.append(resolved)
            return
        for child in sorted(resolved.iterdir()):
            if child.is_symlink():
                continue
            ensure_within(child, resolved, check_symlinks=True)
            _visit(child)

    for raw in inputs:
        p = Path(raw).expanduser()
        if not p.exists():
            raise FileNotFoundError(f'Input path not found: {raw}')
        _visit(p)

    return {
        'pdfs': sorted(pdfs),
        'tex_sources': sorted(tex_sources),
        'text_docs': sorted(text_docs),
        'sidecars': sorted(sidecars),
    }


def load_sidecar_records(sidecar_paths):
    """Load `.bib` and `.jsonl` metadata sidecar rows."""
    rows = []
    for sp in sidecar_paths:
        low = sp.name.lower()
        text = sp.read_text(encoding='utf-8', errors='replace')
        if low.endswith('.bib'):
            for be in parse_bibtex_entries(text):
                if be.get('title') or be.get('arxiv') or be.get('doi') or be.get('file'):
                    be['_sidecar_dir'] = str(sp.parent)
                    rows.append(be)
        elif low.endswith('.jsonl'):
            for line in text.splitlines():
                if not line.strip():
                    continue
                obj = json.loads(line)
                if isinstance(obj, dict):
                    norm_row = {
                        'title': str(obj.get('title') or '').strip(),
                        'year': obj.get('year'),
                        'venue': obj.get('venue'),
                        'arxiv': canonical_arxiv_id(obj.get('arxiv') or obj.get('url') or ''),
                        'doi': canonical_doi(obj.get('doi') or obj.get('url') or ''),
                        'abstract': str(obj.get('abstract') or '').strip(),
                        'url': obj.get('url'),
                        'file': obj.get('file') or obj.get('path') or '',
                        'domain': obj.get('domain'),
                        '_sidecar_dir': str(sp.parent),
                    }
                    rows.append(norm_row)
    return rows


def _classify_pdf_role(heading):
    h = heading.lower()
    if 'abstract' in h:
        return 'abstract'
    if 'intro' in h or 'overview' in h:
        return 'introduction'
    if 'related' in h or 'background' in h or 'preliminar' in h:
        return 'related_work'
    if any(k in h for k in ('limit', 'conclu', 'future', 'discussion')):
        return 'conclusion_limitations'
    if any(k in h for k in ('experiment', 'evaluat', 'result', 'ablation', 'analysis')):
        return 'experiments'
    if any(k in h for k in ('method', 'approach', 'framework', 'model', 'algorithm', 'problem', 'architecture')):
        return 'method'
    return 'body'


def _split_plain_sections(text):
    """Split extracted PDF or Markdown text into semantic sections and extract trailing bibliography refs."""
    lines = (text or '').splitlines()
    sections = []
    cited_ids = set()
    cur_heading = 'Opening'
    cur_role = 'body'
    cur_lines = []
    in_references = False
    ref_lines = []

    def _flush():
        nonlocal cur_lines
        joined = '\n'.join(cur_lines).strip()
        if joined:
            sections.append({'heading': cur_heading, 'role': cur_role, 'text': redact_secrets(joined)})
        cur_lines = []

    for line in lines:
        s = line.strip()
        is_md_head = s.startswith('#') and len(s) < 140
        cand_head = s.lstrip('#').strip() if is_md_head else s
        m_head = _PDF_HEADING_RE.match(cand_head) if len(cand_head) <= 90 else None
        if m_head or (is_md_head and cand_head):
            low_h = cand_head.lower()
            if low_h.startswith(('references', 'bibliography')):
                _flush()
                in_references = True
                continue
            if in_references and low_h.startswith('appendix'):
                in_references = False
            if not in_references:
                _flush()
                cur_heading = cand_head
                cur_role = _classify_pdf_role(cand_head)
                continue
        if in_references:
            ref_lines.append(s)
        else:
            cur_lines.append(line)
    _flush()

    if ref_lines:
        ref_blob = '\n'.join(ref_lines)
        for m in re.finditer(r'(?:arxiv[:\s]+|arxiv\.org/(?:abs|pdf)/)([0-9]{4}\.[0-9]{4,5})', ref_blob, re.I):
            arx = canonical_arxiv_id(m.group(1))
            if arx:
                cited_ids.add(f'arxiv:{arx}')
        for m in re.finditer(r'\b(10\.\d{4,9}/[^\s,;)\]>]+)', ref_blob):
            doi = canonical_doi(m.group(1).rstrip('.'))
            if doi:
                cited_ids.add(f'doi:{doi}')

    if not sections and text.strip():
        sections.append({'heading': 'Full Text', 'role': 'body', 'text': redact_secrets(text.strip())})
    return sections, sorted(cited_ids)


def _parse_single_artifact(task):
    """Worker entrypoint for `ProcessPoolExecutor`: parse one TeX/PDF/text source cleanly."""
    kind, path_str = task
    p = Path(path_str)
    if kind == 'tex' and p.is_file():
        try:
            with open(p, 'rb') as fh:
                if fh.read(5) == b'%PDF-':
                    kind = 'pdf'
        except OSError:
            pass
    if kind == 'tex':
        parsed = parse_latex_source(p)
        if p.is_file():
            fsha = sha256_file(p)
            st = p.stat()
            sig = {'size': st.st_size, 'mtime_ns': st.st_mtime_ns}
        else:
            # Deterministic tree signature
            parts = []
            for sub in sorted(p.rglob('*')):
                if sub.is_file() and not sub.is_symlink():
                    st = sub.stat()
                    parts.append(f'{sub.relative_to(p).as_posix()}:{st.st_size}:{st.st_mtime_ns}')
            fsha = sha256_bytes('\n'.join(parts))
            sig = {'files': len(parts)}
        arx = parsed.get('arxiv') or canonical_arxiv_id(p.stem)
        return {
            'kind': 'tex',
            'path': str(p),
            'stem': _stem_key(p),
            'parent': str(p.parent),
            'file_sha256': fsha,
            'stat_sig': sig,
            'title': parsed.get('title') or '',
            'abstract': parsed.get('abstract') or '',
            'year': parsed.get('year'),
            'venue': parsed.get('venue'),
            'arxiv': arx,
            'arxiv_version': None,
            'doi': parsed.get('doi'),
            'sections': parsed.get('sections') or [],
            'cited_identifiers': parsed.get('cited_identifiers') or [],
            'full_text': parsed.get('full_text') or '',
        }

    if kind == 'pdf':
        fsha = sha256_file(p)
        st = p.stat()
        raw_text, pdf_info = extract_pdf_text_file(p)
        meta = sniff_pdf_metadata(raw_text, filename=p.name, pdf_title=pdf_info.get('pdf_title', ''))
        sections, cited_ids = _split_plain_sections(raw_text)
        # Drop references section from full_text only? Keep full text redacted (bounded to MAX_FULL_TEXT_CHARS).
        clean_full = redact_secrets(strip_invisible_unicode(raw_text))[:MAX_FULL_TEXT_CHARS]
        if meta.get('abstract') and not any(s.get('role') == 'abstract' for s in sections):
            sections.insert(0, {'heading': 'Abstract', 'role': 'abstract', 'text': redact_secrets(meta['abstract'])})
        return {
            'kind': 'pdf',
            'path': str(p),
            'stem': _stem_key(p),
            'parent': str(p.parent),
            'file_sha256': fsha,
            'stat_sig': {'size': st.st_size, 'mtime_ns': st.st_mtime_ns},
            'title': redact_secrets(meta.get('title') or p.stem),
            'abstract': redact_secrets(meta.get('abstract') or ''),
            'year': meta.get('year'),
            'venue': meta.get('venue'),
            'arxiv': meta.get('arxiv'),
            'arxiv_version': meta.get('arxiv_version'),
            'doi': meta.get('doi'),
            'sections': sections,
            'cited_identifiers': cited_ids,
            'full_text': clean_full,
        }

    # Markdown / text document
    fsha = sha256_file(p)
    st = p.stat()
    raw_text = strip_invisible_unicode(p.read_text(encoding='utf-8', errors='replace'))
    sections, cited_ids = _split_plain_sections(raw_text)
    first_heading = ''
    for ln in raw_text.splitlines():
        s = ln.strip().lstrip('#').strip()
        if s:
            first_heading = s[:200]
            break
    meta = sniff_pdf_metadata(raw_text, filename=p.name, pdf_title=first_heading)
    return {
        'kind': 'text',
        'path': str(p),
        'stem': _stem_key(p),
        'parent': str(p.parent),
        'file_sha256': fsha,
        'stat_sig': {'size': st.st_size, 'mtime_ns': st.st_mtime_ns},
        'title': redact_secrets(meta.get('title') or first_heading or p.stem),
        'abstract': redact_secrets(meta.get('abstract') or ''),
        'year': meta.get('year'),
        'venue': meta.get('venue'),
        'arxiv': meta.get('arxiv'),
        'arxiv_version': meta.get('arxiv_version'),
        'doi': meta.get('doi'),
        'sections': sections,
        'cited_identifiers': cited_ids,
        'full_text': redact_secrets(raw_text)[:MAX_FULL_TEXT_CHARS],
    }


def _select_contrastive_sentences(text, max_chars):
    """Prioritize contrastive/limitation sentences in Related Work within `max_chars`."""
    if len(text) <= max_chars:
        return text
    sents = re.split(r'(?<=[.!?])\s+', text)
    picked = [s for s in sents if _CONTRAST_RE.search(s)]
    if not picked:
        picked = sents[:4]
    out = []
    used = 0
    for s in picked:
        if used + len(s) + 1 > max_chars:
            break
        out.append(s)
        used += len(s) + 1
    return ' '.join(out) or text[:max_chars]


def pack_paper_digest(title, abstract, sections, *, year=None, venue=None, arxiv=None, doi=None, token_budget=DEFAULT_PAPER_TOKEN_BUDGET):
    """Compress structured paper sections into a balanced ~4.8k-token distillation digest."""
    max_chars = max(2400, int(token_budget) * CHARS_PER_TOKEN)
    # Slot allocation ratios matching InsightPro source card signal distribution
    ratios = {
        'abstract': 0.09,
        'introduction': 0.18,
        'method': 0.38,
        'experiments': 0.22,
        'conclusion_limitations': 0.09,
        'related_work': 0.04,
    }
    by_slot = {k: [] for k in ratios}
    for sec in sections or []:
        role = sec.get('role') or 'body'
        txt = str(sec.get('text') or '').strip()
        if not txt:
            continue
        heading = str(sec.get('heading') or '').strip()
        block = f'[{heading}]\n{txt}' if heading else txt
        if role in by_slot:
            by_slot[role].append(block)
        else:
            # Generic body sections go to method/experiments context
            by_slot['method'].append(block)

    if abstract and not by_slot['abstract']:
        by_slot['abstract'].append(f'[Abstract]\n{abstract}')

    slot_texts = {k: '\n\n'.join(v) for k, v in by_slot.items()}
    # Compute unused quota spillover into method & experiments
    base_caps = {k: int(max_chars * r) for k, r in ratios.items()}
    surplus = 0
    deficits = []
    for k, cap in base_caps.items():
        actual = len(slot_texts[k])
        if actual < cap:
            surplus += cap - actual
        elif actual > cap and k in ('method', 'experiments', 'introduction', 'conclusion_limitations'):
            deficits.append(k)
    if surplus > 0 and deficits:
        share = surplus // len(deficits)
        for k in deficits:
            base_caps[k] += share

    meta_bits = [f'Title: {title}']
    if year:
        meta_bits.append(f'Year: {year}')
    if venue:
        meta_bits.append(f'Venue: {venue}')
    if arxiv:
        meta_bits.append(f'arXiv: {arxiv}')
    if doi:
        meta_bits.append(f'DOI: {doi}')
    parts = [' | '.join(meta_bits)]

    ordered_slots = ('abstract', 'introduction', 'method', 'experiments', 'conclusion_limitations', 'related_work')
    for slot in ordered_slots:
        txt = slot_texts[slot]
        if not txt:
            continue
        cap = max(300, base_caps[slot])
        if slot == 'related_work':
            clipped = _select_contrastive_sentences(txt, cap)
        elif len(txt) <= cap:
            clipped = txt
        else:
            # Keep 65% head + 35% tail (ablations/sensitivity often live in latter half of experiments/intro)
            head_len = int(cap * 0.65)
            tail_len = max(0, cap - head_len - 20)
            clipped = txt[:head_len].rstrip() + '\n[...]\n' + (txt[-tail_len:].lstrip() if tail_len else '')
        parts.append(clipped)

    digest = '\n\n'.join(parts)
    if len(digest) > max_chars + 600:
        digest = digest[: max_chars + 600]
    return digest


def _pair_and_merge_artifacts(parsed_items, sidecar_rows, *, kb_uid, domain_id='local-domain', existing_used_ids=None):
    """4-tier deterministic pairing (`sidecar` > `arXiv/DOI` > `stem/dir` > `title+year`) & modality fusion."""
    # Group parsed TeX/PDF/text artifacts into candidate paper clusters
    groups = []
    index_arxiv = {}
    index_doi = {}
    index_stem = {}
    index_title = {}

    def _add_to_group(g, item):
        g['items'].append(item)
        if item.get('arxiv'):
            index_arxiv.setdefault(item['arxiv'], g)
        if item.get('doi'):
            index_doi.setdefault(item['doi'], g)
        index_stem.setdefault((item['parent'], item['stem']), g)
        nt = _norm_title(item.get('title'))
        if len(nt) >= 12:
            index_title.setdefault(nt, g)

    # Sort TeX first, then PDF, then text
    order = {'tex': 0, 'pdf': 1, 'text': 2}
    for item in sorted(parsed_items, key=lambda x: (order.get(x['kind'], 9), x['path'])):
        matched_group = None
        if item.get('arxiv') and item['arxiv'] in index_arxiv:
            matched_group = index_arxiv[item['arxiv']]
        elif item.get('doi') and item['doi'] in index_doi:
            matched_group = index_doi[item['doi']]
        elif (item['parent'], item['stem']) in index_stem:
            matched_group = index_stem[(item['parent'], item['stem'])]
        else:
            nt = _norm_title(item.get('title'))
            if len(nt) >= 12 and nt in index_title:
                cand = index_title[nt]
                cy = next((x.get('year') for x in cand['items'] if x.get('year')), None)
                iy = item.get('year')
                if cy is None or iy is None or abs(int(cy) - int(iy)) <= 1:
                    matched_group = cand
        if matched_group is None:
            matched_group = {'items': [], 'sidecar': None}
            groups.append(matched_group)
        _add_to_group(matched_group, item)

    # Attach sidecar metadata rows (K1 file match -> K2 arXiv/DOI -> K4 title; or emit abstract-only paper)
    for row in sidecar_rows:
        target_group = None
        raw_file = str(row.get('file') or '').strip()
        if raw_file:
            resolved_ref = str((Path(row['_sidecar_dir']) / raw_file).resolve()) if not Path(raw_file).is_absolute() else str(Path(raw_file).resolve())
            for g in groups:
                if any(it['path'] == resolved_ref for it in g['items']):
                    target_group = g
                    break
        if target_group is None and row.get('arxiv') and row['arxiv'] in index_arxiv:
            target_group = index_arxiv[row['arxiv']]
        if target_group is None and row.get('doi') and row['doi'] in index_doi:
            target_group = index_doi[row['doi']]
        if target_group is None and row.get('title'):
            nt = _norm_title(row['title'])
            if len(nt) >= 12 and nt in index_title:
                target_group = index_title[nt]
        if target_group is not None:
            if target_group['sidecar'] is None:
                target_group['sidecar'] = row
        elif row.get('title') and (row.get('abstract') or row.get('arxiv') or row.get('doi')):
            groups.append({'items': [], 'sidecar': row})

    used_ids = set(existing_used_ids or set())
    papers = []
    for g in groups:
        items = g['items']
        sc = g['sidecar'] or {}
        tex_item = next((x for x in items if x['kind'] == 'tex'), None)
        pdf_item = next((x for x in items if x['kind'] == 'pdf'), None)
        txt_item = next((x for x in items if x['kind'] == 'text'), None)

        primary = tex_item or pdf_item or txt_item
        kinds_present = {x['kind'] for x in items}
        if 'tex' in kinds_present and 'pdf' in kinds_present:
            source_format = 'tex+pdf'
        elif tex_item:
            source_format = 'tex'
        elif pdf_item:
            source_format = 'pdf'
        elif txt_item:
            source_format = 'markdown'
        else:
            source_format = 'metadata'

        if tex_item and tex_item.get('full_text'):
            reading_basis = 'tex_fulltext'
        elif pdf_item and pdf_item.get('full_text'):
            reading_basis = 'pdf_fulltext'
        elif txt_item and txt_item.get('full_text'):
            reading_basis = 'pdf_fulltext'
        else:
            reading_basis = 'abstract_only'

        title = redact_secrets(strip_invisible_unicode(
            sc.get('title')
            or (tex_item.get('title') if tex_item else '')
            or (pdf_item.get('title') if pdf_item else '')
            or (txt_item.get('title') if txt_item else '')
            or 'Untitled Paper'
        ))
        abstract = redact_secrets(strip_invisible_unicode(
            sc.get('abstract')
            or (tex_item.get('abstract') if tex_item else '')
            or (pdf_item.get('abstract') if pdf_item else '')
            or (txt_item.get('abstract') if txt_item else '')
            or ''
        ))
        year = (
            sc.get('year')
            or (pdf_item.get('year') if pdf_item else None)
            or (tex_item.get('year') if tex_item else None)
            or (txt_item.get('year') if txt_item else None)
        )
        venue = redact_secrets(strip_invisible_unicode(
            sc.get('venue')
            or (pdf_item.get('venue') if pdf_item else None)
            or (tex_item.get('venue') if tex_item else None)
            or (txt_item.get('venue') if txt_item else None)
            or ''
        )) or None
        arxiv = (
            sc.get('arxiv')
            or (tex_item.get('arxiv') if tex_item else None)
            or (pdf_item.get('arxiv') if pdf_item else None)
            or (txt_item.get('arxiv') if txt_item else None)
        )
        arxiv_ver = (pdf_item.get('arxiv_version') if pdf_item else None) or (txt_item.get('arxiv_version') if txt_item else None)
        doi = (
            sc.get('doi')
            or (tex_item.get('doi') if tex_item else None)
            or (pdf_item.get('doi') if pdf_item else None)
            or (txt_item.get('doi') if txt_item else None)
        )

        full_text = (primary.get('full_text') if primary else '') or abstract
        full_text = redact_secrets(strip_invisible_unicode(full_text))[:MAX_FULL_TEXT_CHARS]
        sections = (primary.get('sections') if primary else None) or (
            [{'heading': 'Abstract', 'role': 'abstract', 'text': redact_secrets(abstract)}] if abstract else []
        )
        cited_ids = sorted(
            {
                cid
                for it in items
                for cid in (it.get('cited_identifiers') or [])
            }
        )
        sidecar_sig = ''
        if sc:
            sc_clean = {k: v for k, v in sc.items() if k != '_sidecar_dir'}
            sidecar_sig = '|sc:' + sha256_bytes(json.dumps(sc_clean, sort_keys=True))
        if primary and items:
            src_hash_input = '|'.join(sorted(it['file_sha256'] for it in items)) + sidecar_sig
        else:
            src_hash_input = json.dumps({'title': title, 'arxiv': arxiv, 'doi': doi, 'abstract': abstract}, sort_keys=True) + sidecar_sig
        source_sha256 = sha256_bytes(src_hash_input)
        text_sha256 = sha256_bytes(full_text)

        identity_key = (
            f'arxiv:{arxiv}' if arxiv else (f'doi:{doi}' if doi else f'sha256:{source_sha256}')
        )
        pid = mint_local_paper_id(kb_uid, identity_key, used_ids=used_ids)
        raw_ext_url = sc.get('url') or (f'https://arxiv.org/abs/{arxiv}' if arxiv else (f'https://doi.org/{doi}' if doi else None))
        external_url = redact_secrets(raw_ext_url) if raw_ext_url else None

        digest = pack_paper_digest(
            title,
            abstract,
            sections,
            year=year,
            venue=venue,
            arxiv=arxiv,
            doi=doi,
        )
        acronyms = extract_acronym_pairs(title + '\n' + abstract + '\n' + digest[:6000])
        papers.append(
            {
                'paper_id': pid,
                'source_sha256': source_sha256,
                'text_sha256': text_sha256,
                'identity_key': identity_key,
                'domain': sc.get('domain') or domain_id,
                'title': redact_secrets(title),
                'abstract': redact_secrets(abstract),
                'year': int(year) if year is not None and str(year).isdigit() else None,
                'venue': redact_secrets(venue) if venue else None,
                'arxiv': arxiv,
                'arxiv_version': arxiv_ver,
                'doi': doi,
                'source_format': source_format,
                'reading_basis': reading_basis,
                'external_url': external_url,
                'source_paths': [it['path'] for it in items],
                'sections': sections,
                'full_text': full_text,
                'char_count': len(full_text),
                'digest': digest,
                'digest_chars': len(digest),
                'cited_identifiers': cited_ids,
                'acronyms': acronyms,
            }
        )
    return papers


def ingest_inputs(
    inputs,
    *,
    kb_dir,
    kb_uid,
    domain_id='local-domain',
    workers=None,
    existing_used_ids=None,
):
    """Discover, parse in parallel (`ProcessPoolExecutor`), pair, and atomically checkpoint parsed paper sources."""
    discovered = discover_inputs(inputs)
    sidecar_rows = load_sidecar_records(discovered['sidecars'])
    tasks = (
        [('tex', str(p)) for p in discovered['tex_sources']]
        + [('pdf', str(p)) for p in discovered['pdfs']]
        + [('text', str(p)) for p in discovered['text_docs']]
    )
    if not tasks and not sidecar_rows:
        raise ValueError('No supported papers (.pdf, .tex, .tar.gz, .zip, .md, .txt, .bib, .jsonl) found in inputs')

    parsed_items = []
    parse_errors = []
    max_workers = max(1, min(len(tasks) or 1, int(workers or os.cpu_count() or 4)))
    main_file = getattr(sys.modules.get('__main__'), '__file__', None)
    can_spawn_process = bool(main_file and main_file != '<stdin>' and Path(str(main_file)).is_file())
    if len(tasks) <= 1 or max_workers == 1:
        for t in tasks:
            try:
                parsed_items.append(_parse_single_artifact(t))
            except (OSError, ValueError, UnsafeArchiveError) as exc:
                parse_errors.append({'path': t[1], 'error': str(exc)})
    elif can_spawn_process:
        try:
            with ProcessPoolExecutor(max_workers=max_workers) as pool:
                for t, res_or_exc in zip(tasks, _map_safe(pool, tasks)):
                    if isinstance(res_or_exc, Exception):
                        parse_errors.append({'path': t[1], 'error': str(res_or_exc)})
                    else:
                        parsed_items.append(res_or_exc)
        except BrokenProcessPool:
            parsed_items.clear()
            parse_errors.clear()
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                for t, res_or_exc in zip(tasks, _map_safe(pool, tasks)):
                    if isinstance(res_or_exc, Exception):
                        parse_errors.append({'path': t[1], 'error': str(res_or_exc)})
                    else:
                        parsed_items.append(res_or_exc)
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            for t, res_or_exc in zip(tasks, _map_safe(pool, tasks)):
                if isinstance(res_or_exc, Exception):
                    parse_errors.append({'path': t[1], 'error': str(res_or_exc)})
                else:
                    parsed_items.append(res_or_exc)

    papers = _pair_and_merge_artifacts(
        parsed_items,
        sidecar_rows,
        kb_uid=kb_uid,
        domain_id=domain_id,
        existing_used_ids=existing_used_ids,
    )
    sources_dir = ensure_within(Path(kb_dir) / 'build' / 'sources', Path(kb_dir))
    sources_dir.mkdir(parents=True, exist_ok=True)
    for p in papers:
        src_ckpt = ensure_within(sources_dir / f'{p["source_sha256"]}.json', Path(kb_dir))
        if not src_ckpt.is_file():
            atomic_write_json(src_ckpt, p)
    return papers, parse_errors


def _map_safe(pool, tasks):
    futures = [pool.submit(_parse_single_artifact, t) for t in tasks]
    out = []
    for fut in futures:
        try:
            out.append(fut.result())
        except Exception as exc:
            out.append(exc)
    return out


__all__ = [
    'DEFAULT_PAPER_TOKEN_BUDGET',
    'discover_inputs',
    'ingest_inputs',
    'load_sidecar_records',
    'pack_paper_digest',
]
