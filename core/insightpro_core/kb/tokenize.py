"""Stdlib-only multilingual (EN/CJK), CamelCase, acronym, and char n-gram tokenizer + FTS5 query sanitizer."""
from collections import Counter
import re
import unicodedata

_CJK_RE = re.compile(r'[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+')
_WORD_RE = re.compile(r'[A-Za-z0-9]+(?:[_-][A-Za-z0-9]+)*')
_CAMEL_SPLIT_RE = re.compile(r'[A-Z]+(?=[A-Z][a-z]|\d|$)|[A-Z]?[a-z]+|\d+')

ALLOWED_FTS_FIELDS = ('statement', 'mechanism', 'scope', 'techniques', 'members', 'title')

STOPWORDS = frozenset(
    {
        'a', 'an', 'and', 'are', 'as', 'at', 'be', 'been', 'being', 'both', 'but', 'by', 'can',
        'could', 'did', 'do', 'does', 'doing', 'done', 'during', 'each', 'for', 'from', 'had',
        'has', 'have', 'having', 'he', 'her', 'here', 'hers', 'him', 'his', 'how', 'i', 'if',
        'in', 'into', 'is', 'it', 'its', 'just', 'may', 'might', 'more', 'most', 'must', 'no',
        'nor', 'not', 'of', 'on', 'only', 'or', 'other', 'our', 'ours', 'out', 'over', 'per',
        'same', 'she', 'should', 'so', 'some', 'such', 'than', 'that', 'the', 'their', 'theirs',
        'them', 'then', 'there', 'these', 'they', 'this', 'those', 'through', 'to', 'too',
        'under', 'until', 'up', 'upon', 'use', 'used', 'using', 'very', 'via', 'was', 'we',
        'were', 'what', 'when', 'where', 'which', 'while', 'who', 'why', 'will', 'with',
        'without', 'would', 'you', 'your',
    }
)

# Compact bilingual seed terms for cross-lingual EN <-> ZH retrieval without external NLP libraries.
BILINGUAL_GLOSSARY = {
    '推荐': ('recommendation', 'recommender', 'recsys'),
    '推荐系统': ('recommender', 'recommendation', 'system', 'recsys'),
    '序列推荐': ('sequential', 'recommendation', 'session'),
    '协同过滤': ('collaborative', 'filtering', 'cf'),
    '冷启动': ('cold', 'start'),
    '去偏': ('debiasing', 'unbiased', 'bias'),
    '曝光偏差': ('exposure', 'bias', 'propensity'),
    '流行度偏差': ('popularity', 'bias', 'long', 'tail'),
    '点击率': ('ctr', 'click', 'through', 'rate'),
    '对比学习': ('contrastive', 'learning'),
    '图神经网络': ('gnn', 'graph', 'neural', 'network'),
    '注意力': ('attention', 'self', 'transformer'),
    '召回': ('retrieval', 'candidate', 'generation'),
    '排序': ('ranking', 'reranking'),
    '重排': ('reranking', 'diversity'),
    '强化学习': ('reinforcement', 'learning', 'rl'),
    '蒸馏': ('distillation', 'knowledge', 'distillation'),
    '不确定性': ('uncertainty', 'calibration'),
    'recsys': ('recommender', 'recommendation', '推荐'),
    'collaborative': ('协同过滤', 'cf'),
    'sequential': ('序列推荐', 'session'),
    'debiasing': ('去偏', 'unbiased', 'ips', 'propensity'),
    'cold': ('冷启动',),
    'contrastive': ('对比学习', 'ssl'),
    'gnn': ('图神经网络', 'graph'),
    'ctr': ('点击率', 'click', 'through'),
}

_ACRONYM_DEF_RE = re.compile(
    r'([A-Za-z][A-Za-z0-9-]{2,}(?:\s+[A-Za-z0-9][A-Za-z0-9-]{1,}){1,7})\s*\(([A-Z][A-Za-z0-9-]{1,11})\)'
)
_REV_ACRONYM_DEF_RE = re.compile(
    r'\b([A-Z][A-Za-z0-9-]{1,11})\s*\(([A-Za-z][A-Za-z0-9-]{2,}(?:\s+[A-Za-z0-9][A-Za-z0-9-]{1,}){1,7})\)'
)


def strip_invisible_unicode(text):
    """Strip zero-width, bidi control (`Cf`), and Unicode Tag characters (`U+E0000..U+E007F`)."""
    if not text:
        return ''
    out = []
    for ch in str(text):
        cp = ord(ch)
        if 0xE0000 <= cp <= 0xE007F:
            continue
        if unicodedata.category(ch) == 'Cf':
            continue
        out.append(ch)
    return ''.join(out)


def _split_camel_and_digits(token):
    parts = _CAMEL_SPLIT_RE.findall(token)
    out = []
    low = token.lower()
    if low:
        out.append(low)
    for p in parts:
        pl = p.lower()
        if pl and pl not in out:
            out.append(pl)
    return out


def _cjk_tokens(run, *, include_unigrams=True):
    out = []
    n = len(run)
    if n == 1:
        return [run]
    for i in range(n - 1):
        out.append(run[i : i + 2])
    if include_unigrams:
        for ch in run:
            out.append(ch)
    return out


def extract_index_tokens(text):
    """Extract normalized EN, CamelCase sub-tokens, and CJK bigram+unigram tokens for FTS indexing."""
    clean = unicodedata.normalize('NFKC', strip_invisible_unicode(text or ''))
    tokens = []
    for m in re.finditer(r'[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+|[A-Za-z0-9]+(?:[_-][A-Za-z0-9]+)*', clean):
        seg = m.group(0)
        if _CJK_RE.fullmatch(seg):
            tokens.extend(_cjk_tokens(seg, include_unigrams=True))
        else:
            whole = seg.lower()
            if whole:
                tokens.append(whole)
            for piece in re.split(r'[_-]+', seg):
                if not piece:
                    continue
                for sub in _split_camel_and_digits(piece):
                    if sub != whole:
                        tokens.append(sub)
    return tokens


def normalize_for_fts(text):
    """Produce a space-joined token string suitable for SQLite FTS5 `porter unicode61`."""
    return ' '.join(extract_index_tokens(text))


def extract_query_groups(query):
    """Group query terms into per-concept token groups (for AND across concepts, OR within CamelCase/subtokens)."""
    clean = unicodedata.normalize('NFKC', strip_invisible_unicode(query or ''))
    groups = []
    for m in re.finditer(r'[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+|[A-Za-z0-9]+(?:[_-][A-Za-z0-9]+)*', clean):
        seg = m.group(0)
        if _CJK_RE.fullmatch(seg):
            for bg in _cjk_tokens(seg, include_unigrams=(len(seg) == 1)):
                groups.append([bg])
        else:
            whole = seg.lower()
            pieces = [p for p in re.split(r'[_-]+', seg) if p]
            if len(pieces) > 1:
                # Split hyphen/underscore compounds into required parts (keeps CamelCase whole-word precision too).
                for piece in pieces:
                    subs = _split_camel_and_digits(piece)
                    if subs:
                        groups.append(subs if len(subs) > 1 else [subs[0]])
            else:
                subs = _split_camel_and_digits(seg)
                if subs:
                    groups.append([whole] if whole else subs)
    return groups


def sanitize_fts_query(query, *, mode='all', fields=None):
    """Build a safe SQLite FTS5 MATCH expression immune to syntax errors on punctuation/operators."""
    groups = extract_query_groups(query)
    if not groups:
        return ''
    col_prefix = ''
    if fields:
        cols = []
        for f in (fields.split(',') if isinstance(fields, str) else fields):
            name = str(f or '').strip().lower()
            if name in ALLOWED_FTS_FIELDS:
                cols.append(f'{name}_tok')
        if cols:
            col_prefix = '{' + ' '.join(dict.fromkeys(cols)) + '} : '

    def _quote(tok):
        escaped = tok.replace('"', '""')
        return f'"{escaped}"'

    clauses = []
    for grp in groups:
        uniq = list(dict.fromkeys(grp))
        if len(uniq) == 1:
            clauses.append(_quote(uniq[0]))
        else:
            clauses.append('(' + ' OR '.join(_quote(t) for t in uniq) + ')')
    joiner = ' AND ' if mode == 'all' else ' OR '
    expr = joiner.join(clauses)
    if col_prefix and len(clauses) > 1:
        expr = f'({expr})'
    return col_prefix + expr


def extract_feature_weights(text, *, include_char_ngrams=True):
    """Build weighted term dict for pure-Python TF-IDF / BM25 cosine similarity (subwords + CJK + char 3/4-grams)."""
    clean = unicodedata.normalize('NFKC', strip_invisible_unicode(text or ''))
    counts = Counter()
    raw_tokens = extract_index_tokens(clean)
    filtered = []
    for tok in raw_tokens:
        if len(tok) == 1 and tok.isascii() and not tok.isdigit():
            continue
        if tok in STOPWORDS:
            continue
        counts[f't:{tok}'] += 1.0
        filtered.append(tok)

    # Word bigrams on non-CJK adjacent tokens
    ascii_toks = [t for t in filtered if t.isascii()]
    for i in range(len(ascii_toks) - 1):
        counts[f'b:{ascii_toks[i]}_{ascii_toks[i + 1]}'] += 0.6

    if include_char_ngrams:
        seen_words = set()
        for tok in ascii_toks:
            if len(tok) < 4 or tok in seen_words:
                continue
            seen_words.add(tok)
            if len(seen_words) > 120:
                break
            padded = f'^{tok}$'
            for n in (3, 4):
                if len(padded) >= n:
                    for i in range(len(padded) - n + 1):
                        counts[f'c:{padded[i : i + n]}'] += 0.35
    return dict(counts)


def extract_acronym_pairs(text):
    """Extract plausible `(acronym_lower, full_phrase_lower)` pairs from `Full Phrase (ACR)` text patterns."""
    if not text:
        return []
    clean = unicodedata.normalize('NFKC', str(text))
    pairs = []
    seen = set()

    def _plausible(phrase, acr):
        acr_letters = [c.lower() for c in acr if c.isalpha()]
        if len(acr_letters) < 2:
            return False
        words = [w.lower() for w in re.findall(r'[A-Za-z0-9]+', phrase) if w.lower() not in ('of', 'and', 'for', 'the', 'in', 'to', 'on', 'with')]
        if not words or len(words) > 10:
            return False
        initials = [w[0] for w in words]
        # Accept when acronym matches initials subsequence or prefix chars of phrase words.
        idx = 0
        for ch in acr_letters:
            found = False
            while idx < len(words):
                if words[idx][0] == ch or (len(words[idx]) > 1 and ch in words[idx]):
                    found = True
                    idx += 1
                    break
                idx += 1
            if not found:
                return acr_letters[0] in initials and len(words) >= 2 and sum(c in ''.join(initials) for c in acr_letters) >= len(acr_letters) - 1
        return True

    for m in _ACRONYM_DEF_RE.finditer(clean):
        phrase, acr = ' '.join(m.group(1).split()), m.group(2).strip()
        if _plausible(phrase, acr):
            key = (acr.lower(), phrase.lower())
            if key not in seen:
                seen.add(key)
                pairs.append(key)
    for m in _REV_ACRONYM_DEF_RE.finditer(clean):
        acr, phrase = m.group(1).strip(), ' '.join(m.group(2).split())
        if _plausible(phrase, acr):
            key = (acr.lower(), phrase.lower())
            if key not in seen:
                seen.add(key)
                pairs.append(key)
    return pairs


def expand_query_terms(query, alias_map=None, neighbor_map=None):
    """Expand query tokens with bilingual glossary, corpus-mined acronyms, and PMI co-occurrence neighbors."""
    base_weights = extract_feature_weights(query, include_char_ngrams=True)
    expanded = dict(base_weights)
    raw_terms = extract_index_tokens(query)
    # Also check raw CJK runs of len >= 2 in glossary
    cjk_runs = _CJK_RE.findall(unicodedata.normalize('NFKC', str(query or '')))
    lookup_keys = list(dict.fromkeys(raw_terms + cjk_runs))

    for term in lookup_keys:
        if term in BILINGUAL_GLOSSARY:
            for rel in BILINGUAL_GLOSSARY[term]:
                for tok in extract_index_tokens(rel):
                    if tok not in STOPWORDS:
                        expanded[f't:{tok}'] = max(expanded.get(f't:{tok}', 0.0), 0.45)
        if alias_map and term in alias_map:
            for expansion_text in alias_map[term]:
                for tok in extract_index_tokens(expansion_text):
                    if tok not in STOPWORDS:
                        expanded[f't:{tok}'] = max(expanded.get(f't:{tok}', 0.0), 0.40)
        if neighbor_map and term in neighbor_map:
            for nbr_tok, weight in neighbor_map[term]:
                expanded[f't:{nbr_tok}'] = max(expanded.get(f't:{nbr_tok}', 0.0), min(0.38, float(weight)))
    return expanded
