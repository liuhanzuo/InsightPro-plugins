#!/usr/bin/env python3
"""Read-only command-line client for the public InsightPro API.

InsightPro organises ten years of AI papers into 856 research domains and distils, for each
domain, shared *insights* (mechanisms and regularities, with the conditions under which they
hold) and *problems* (recurring bottlenecks and open challenges). Every entry links back to
its supporting papers.

No API key is needed. Python 3.8+ standard library only.
Service: --base, the INSIGHTPRO_API_BASE_URL environment variable, or https://insightpro-api.einsia.ai

Commands (text output by default; add --json for the raw API response):
  domains  QUERY...                 rank the 856 domains by meaning for a question
  names    KEYWORDS...              find domains by words in their name or id
  domain   DOMAIN_ID                domain details plus its top insights and problems
  entries  DOMAIN_ID --kind K       page through a domain's insights or problems
  semantic QUERY... [--domain ID]   insights / problems closest in meaning to a description
  search   QUERY... [--domain ID]   lexical (BM25) search; best for exact terms and acronyms
  entry    ENTRY_ID                 one insight or problem in full, with member evidence
  paper    PAPER_ID | ARXIV_ID      one source paper and its structured card
  papers   PAPER_ID...              several papers at once (up to 50)
  stats                             snapshot counts
"""
import argparse
import json
import os
import re
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

PUBLIC_API = 'https://insightpro-api.einsia.ai'
USER_AGENT = 'insightpro-plugin/0.1 (+https://github.com/Einsia/InsightPro)'
ARXIV_ID = re.compile(r'^(\d{4}\.\d{4,5})(v\d+)?$|^[a-z\-]+(\.[A-Z]{2})?/\d{7}(v\d+)?$')


class APIError(RuntimeError):
    def __init__(self, message, transient=False):
        super().__init__(message)
        self.transient = transient


class Client:
    def __init__(self, base, lang='en', timeout=60, retries=2):
        self.base = base.rstrip('/')
        if self.base.endswith('/api/v1'):
            self.base = self.base[:-len('/api/v1')]
        self.lang = lang
        self.timeout = timeout
        self.retries = retries

    def url(self, path, params=None):
        query = {k: v for k, v in (params or {}).items() if v not in (None, '')}
        query.setdefault('lang', self.lang)
        return f'{self.base}/api/v1{path}?{urlencode(query)}'

    def request(self, path, params=None, body=None):
        url = self.url(path, params)
        data = json.dumps(body).encode() if body is not None else None
        headers = {'User-Agent': USER_AGENT, 'Accept': 'application/json'}
        if data is not None:
            headers['Content-Type'] = 'application/json'
        last = None
        for attempt in range(self.retries + 1):
            try:
                with urlopen(Request(url, data=data, headers=headers), timeout=self.timeout) as resp:
                    payload = json.loads(resp.read().decode('utf-8'))
                if not payload.get('ok', False):
                    raise APIError(f'{url}: {payload.get("error") or payload}')
                return payload
            except HTTPError as exc:
                detail = exc.read().decode('utf-8', 'replace')[:300]
                transient = exc.code >= 500 or exc.code == 429
                last = APIError(f'HTTP {exc.code} for {url}: {detail}', transient=transient)
                if not transient:
                    break
            except (URLError, TimeoutError, OSError, ValueError) as exc:
                last = APIError(f'{type(exc).__name__} for {url}: {exc}', transient=True)
            if attempt < self.retries:
                time.sleep(1.5 * (attempt + 1))
        raise last


# ---------- formatting ----------

def clip(text, width):
    text = ' '.join(str(text or '').split())
    if width and len(text) > width:
        return text[:width - 1].rstrip() + '…'
    return text


def counts_line(c):
    c = c or {}
    return f'{c.get("insights", 0)} insights · {c.get("problems", 0)} problems · {c.get("papers", 0)} papers'


def domain_name(d):
    return d.get('name_en') or d.get('name') or d.get('id')


def fmt_entry(e, width, indent='   '):
    kind = 'insight' if e.get('kind') == 'insight' else 'problem'
    head = f'[{kind}] {e.get("id")}  ({e.get("paper_count", 0)} supporting papers)'
    if e.get('unit') and e.get('unit') not in str(e.get('id')):
        head += f'  domain: {e.get("unit")}'
    if e.get('score') is not None:
        head += f'  score {e["score"]:.3f}' if isinstance(e['score'], (int, float)) else ''
    lines = [head, f'{indent}{clip(e.get("statement"), width)}']
    if e.get('mechanism'):
        lines.append(f'{indent}mechanism: {clip(e["mechanism"], width)}')
    if e.get('scope'):
        lines.append(f'{indent}scope: {clip(e["scope"], width)}')
    techs = [t.get('name') for t in (e.get('techniques') or []) if isinstance(t, dict) and t.get('name')]
    if techs:
        lines.append(f'{indent}techniques: {clip(", ".join(techs[:8]), width)}')
    return '\n'.join(lines)


def fmt_paper(p, base, width):
    pid = p.get('paper_id') or p.get('id')
    lines = [f'[{pid}] {p.get("title")}']
    meta = [str(x) for x in (p.get('year'), p.get('venue')) if x]
    if p.get('arxiv'):
        meta.append(f'arXiv:{p["arxiv"]}')
    if meta:
        lines.append('   ' + ' · '.join(meta))
    lines.append(f'   record: {base}/api/v1/papers/{pid}' + (f'   arXiv: https://arxiv.org/abs/{p["arxiv"]}' if p.get('arxiv') else ''))
    if p.get('thesis'):
        lines.append(f'   thesis: {clip(p["thesis"], width)}')
    prob = p.get('problem') or {}
    if isinstance(prob, dict) and prob.get('statement'):
        lines.append(f'   problem: {clip(prob["statement"], width)}')
    ins = p.get('insight') or {}
    if isinstance(ins, dict):
        if ins.get('statement'):
            lines.append(f'   insight: {clip(ins["statement"], width)}')
        for key in ('works_when', 'fails_when'):
            if ins.get(key):
                lines.append(f'   {key.replace("_", " ")}: {clip(ins[key], width)}')
    ev = p.get('evaluation') or {}
    if isinstance(ev, dict) and ev.get('headline_result'):
        lines.append(f'   headline result: {clip(ev["headline_result"], width)}')
    doms = p.get('domains') or []
    if doms:
        names = [d.get('id', d) if isinstance(d, dict) else d for d in doms]
        lines.append(f'   domains: {", ".join(map(str, names[:8]))}')
    if not p.get('source_card_available', True):
        lines.append('   (no structured source card; metadata only)')
    return '\n'.join(lines)


def page_note(page, noun='results'):
    if not page:
        return ''
    if page.get('has_more'):
        return f'(more {noun} available: rerun with --offset {page.get("next_offset")})'
    return ''


# ---------- commands ----------

def cmd_domains(c, a):
    r = c.request('/domains/search', {'q': ' '.join(a.query), 'limit': a.limit, 'evidence': a.evidence})
    if a.json:
        return r
    out = []
    for i, d in enumerate(r['data'], 1):
        out.append(f'{i}. {d["id"]} — {domain_name(d)}  (score {d.get("score", 0):.3f})')
        out.append(f'   {counts_line(d.get("counts"))}')
        for m in d.get('matches') or []:
            out.append(f'   · [{m.get("kind")}] {m.get("id")}: {clip(m.get("statement"), a.width)}')
    out.append('Ranked by meaning (embeddings + lexical). Open a domain with: domain <id>')
    return '\n'.join(out)


def cmd_names(c, a):
    r = c.request('/domains', {'q': ' '.join(a.query), 'limit': a.limit, 'offset': a.offset})
    if a.json:
        return r
    out = [f'{d["id"]} — {domain_name(d)}  ({counts_line(d.get("counts"))})' for d in r['data']]
    if not out:
        out.append('No domain name matches. Try: domains "<the question in plain words>" (search by meaning).')
    note = page_note(r.get('page'), 'domains')
    return '\n'.join(out + ([note] if note else []))


def cmd_domain(c, a):
    r = c.request(f'/domains/{quote(a.id, safe="")}/overview', {'limit': a.limit})
    if a.json:
        return r
    d = r['data']
    out = [f'{d["id"]} — {domain_name(d)}', f'{counts_line(d.get("counts"))}']
    if d.get('description') or d.get('description_en'):
        out.append(clip(d.get('description_en') or d.get('description'), 0))
    for kind in ('insights', 'problems'):
        items = d.get(kind) or []
        out.append(f'\nTop {len(items)} {kind} (by supporting papers):')
        out.extend(fmt_entry(e, a.width) for e in items)
        nxt = d.get(f'{kind}_next_offset')
        if nxt:
            out.append(f'(more: entries {d["id"]} --kind {kind[:-1]} --offset {nxt})')
    return '\n'.join(out)


def cmd_entries(c, a):
    kind = a.kind + 's'
    r = c.request(f'/domains/{quote(a.id, safe="")}/{kind}', {'q': a.q, 'sort': a.sort, 'limit': a.limit,
                                                               'offset': a.offset, 'mode': a.mode})
    if a.json:
        return r
    out = [fmt_entry(e, a.width) for e in r['data']] or [f'No {kind} returned.']
    note = page_note(r.get('page'), kind)
    return '\n'.join(out + ([note] if note else []))


def cmd_semantic(c, a):
    r = c.request('/search/semantic', {'q': ' '.join(a.query), 'kind': a.kind, 'unit': a.domain, 'limit': a.limit,
                                       'sort': a.sort})
    if a.json:
        return r
    return '\n'.join(fmt_entry(e, a.width) for e in r['data']) or 'No entries returned.'


def cmd_search(c, a):
    r = c.request('/search', {'q': ' '.join(a.query), 'kind': a.kind, 'unit': a.domain, 'mode': a.mode,
                              'limit': a.limit, 'offset': a.offset})
    if a.json:
        return r
    out = [fmt_entry(e, a.width) for e in r['data']]
    if not out:
        out.append('No lexical match. For paraphrases use: semantic "<description>"; '
                   'for broader matching add --mode any.')
    note = page_note(r.get('page'))
    return '\n'.join(out + ([note] if note else []))


def cmd_entry(c, a):
    r = c.request(f'/entries/{quote(a.id, safe="")}')
    if a.json:
        return r
    e = r['data']
    out = [fmt_entry(e, 0)]
    if e.get('first_seen'):
        out.append(f'   first seen: paper {e["first_seen"].get("paper")} ({e["first_seen"].get("year")})')
    for pair in (e.get('conditional_pairs') or [])[:3]:
        out.append(f'   condition: {clip(pair.get("a"), a.width)} / {clip(pair.get("b"), a.width)}'
                   f' — {clip(pair.get("why"), a.width)}')
    papers = e.get('supporting_papers') or []
    out.append(f'   supporting papers ({len(papers)}): {", ".join(map(str, papers[:a.papers]))}'
               + (' …' if len(papers) > a.papers else ''))
    members = e.get('members') or []
    if members:
        out.append(f'\nMember evidence ({len(members)} total, showing {min(a.members, len(members))}):')
        for m in members[:a.members]:
            out.append(f'  - {m.get("id")}: {clip(m.get("statement"), a.width)}')
            for key in ('works_when', 'fails_when'):
                if m.get(key):
                    out.append(f'      {key.replace("_", " ")}: {clip(m[key], a.width)}')
            if m.get('supporting_papers'):
                out.append(f'      papers: {", ".join(map(str, m["supporting_papers"][:6]))}')
    out.append('Read a paper with: paper <id>   (several: papers <id> <id> ...)')
    return '\n'.join(out)


def cmd_paper(c, a):
    key = re.sub(r'^(arxiv:|https?://arxiv\.org/(abs|pdf)/)', '', a.id.strip(), flags=re.I)
    if key.lower().endswith('.pdf'):
        key = key[:-4]
    if key.isdigit():
        r = c.request(f'/papers/{key}')
        papers = [r['data']]
    elif ARXIV_ID.match(key):
        r = c.request('/papers/by-arxiv', {'id': key})
        papers = r['data']
    else:
        raise APIError(f'not a numeric InsightPro paper id or an arXiv id: {a.id}')
    if a.json:
        return r
    if not papers:
        return f'No InsightPro paper with arXiv id {key} (the library covers only part of the literature).'
    return '\n\n'.join(fmt_paper(p, c.base, a.width) for p in papers)


def cmd_papers(c, a):
    ids = [int(x) for x in a.ids]
    r = c.request('/papers/batch', body={'ids': ids[:50]})
    if a.json:
        return r
    data = r['data']
    out = [fmt_paper(p, c.base, a.width) for p in data.get('papers') or []]
    if data.get('missing_ids'):
        out.append(f'missing ids: {", ".join(map(str, data["missing_ids"]))}')
    if len(ids) > 50:
        out.append(f'only the first 50 of {len(ids)} ids were requested')
    return '\n\n'.join(out)


def cmd_stats(c, a):
    r = c.request('/stats')
    if a.json:
        return r
    d = r['data']
    by = d.get('by_kind') or {}
    return (f'InsightPro at {c.base}: {d.get("domains")} domains, {by.get("insight")} insights, '
            f'{by.get("problem")} problems, {d.get("papers")} papers ({d.get("source_cards")} with structured cards)')


def build_parser():
    # Global options are accepted before or after the subcommand.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--base', default=argparse.SUPPRESS,
                        help='service root (default: $INSIGHTPRO_API_BASE_URL or ' + PUBLIC_API + ')')
    common.add_argument('--lang', choices=['en', 'zh'], default=argparse.SUPPRESS, help='language of returned text (en)')
    common.add_argument('--json', action='store_true', default=argparse.SUPPRESS, help='print the raw API JSON')
    common.add_argument('--width', type=int, default=argparse.SUPPRESS,
                        help='truncate long text fields to N chars (default 320, 0 = no limit)')
    common.add_argument('--timeout', type=int, default=argparse.SUPPRESS, help='seconds per request (60)')
    p = argparse.ArgumentParser(prog='insightpro.py', description=__doc__, parents=[common],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest='cmd', required=True)

    s = sub.add_parser('domains', parents=[common], help='rank domains by meaning for a question')
    s.add_argument('query', nargs='+'); s.add_argument('--limit', type=int, default=8)
    s.add_argument('--evidence', type=int, default=3, help='closest entries shown per domain')
    s.set_defaults(func=cmd_domains)

    s = sub.add_parser('names', parents=[common], help='find domains by name or id keywords')
    s.add_argument('query', nargs='+'); s.add_argument('--limit', type=int, default=20)
    s.add_argument('--offset', type=int, default=0); s.set_defaults(func=cmd_names)

    s = sub.add_parser('domain', parents=[common], help='domain details with top insights and problems')
    s.add_argument('id'); s.add_argument('--limit', type=int, default=8); s.set_defaults(func=cmd_domain)

    s = sub.add_parser('entries', parents=[common], help="page through a domain's insights or problems")
    s.add_argument('id'); s.add_argument('--kind', choices=['insight', 'problem'], required=True)
    s.add_argument('--sort', choices=['paper_count'], default=None)
    s.add_argument('--q', default=None, help='lexical filter within the domain')
    s.add_argument('--mode', choices=['all', 'any'], default='all')
    s.add_argument('--limit', type=int, default=20); s.add_argument('--offset', type=int, default=0)
    s.set_defaults(func=cmd_entries)

    s = sub.add_parser('semantic', parents=[common], help='entries closest in meaning to a description')
    s.add_argument('query', nargs='+'); s.add_argument('--kind', choices=['insight', 'problem'])
    s.add_argument('--domain', help='restrict to one domain id (much more precise than searching all domains)')
    s.add_argument('--sort', choices=['relevance', 'paper_count'], default='relevance')
    s.add_argument('--limit', type=int, default=10)
    s.set_defaults(func=cmd_semantic)

    s = sub.add_parser('search', parents=[common], help='lexical BM25 search over entries')
    s.add_argument('query', nargs='+'); s.add_argument('--kind', choices=['insight', 'problem'])
    s.add_argument('--domain', help='restrict to one domain id')
    s.add_argument('--mode', choices=['all', 'any'], default='all')
    s.add_argument('--limit', type=int, default=10); s.add_argument('--offset', type=int, default=0)
    s.set_defaults(func=cmd_search)

    s = sub.add_parser('entry', parents=[common], help='one entry in full')
    s.add_argument('id'); s.add_argument('--members', type=int, default=5)
    s.add_argument('--papers', type=int, default=20); s.set_defaults(func=cmd_entry)

    s = sub.add_parser('paper', parents=[common], help='one paper by numeric id or arXiv id')
    s.add_argument('id'); s.set_defaults(func=cmd_paper)

    s = sub.add_parser('papers', parents=[common], help='up to 50 papers by numeric id')
    s.add_argument('ids', nargs='+'); s.set_defaults(func=cmd_papers)

    s = sub.add_parser('stats', parents=[common], help='snapshot counts'); s.set_defaults(func=cmd_stats)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    defaults = {'base': os.environ.get('INSIGHTPRO_API_BASE_URL') or PUBLIC_API, 'lang': 'en', 'json': False,
                'width': 320, 'timeout': 60}
    for key, value in defaults.items():
        if not hasattr(args, key):
            setattr(args, key, value)
    client = Client(args.base, lang=args.lang, timeout=args.timeout)
    try:
        result = args.func(client, args)
    except APIError as exc:
        print(f'InsightPro API error: {exc}', file=sys.stderr)
        if exc.transient:
            print('The service may be temporarily unavailable; report this rather than guessing results.', file=sys.stderr)
        else:
            print('Check the id or arguments; find valid ids with: domains / names / semantic / search.', file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f'insightpro.py: {exc}', file=sys.stderr)
        return 2
    if isinstance(result, (dict, list)):
        print(json.dumps(result, ensure_ascii=False, indent=1))
    else:
        print(result)
    return 0


if __name__ == '__main__':
    sys.exit(main())
