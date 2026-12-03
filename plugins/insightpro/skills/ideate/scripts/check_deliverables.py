#!/usr/bin/env python3
"""Check an InsightPro ideate run folder against the deliverable requirements of the protocol.

Usage: python3 check_deliverables.py <run folder>
Exit code 0 when everything required is present, 1 otherwise. Python 3 standard library only.
"""
import json
import sys
from pathlib import Path

IDEA_FIELDS = ['title', 'problem', 'mechanism', 'previous_work', 'novelty_check', 'experiment',
               'failure_conditions', 'scientific_potential']
WORK_FIELDS = ['title', 'url', 'read_depth', 'source_location', 'overlap', 'difference']
NOVELTY_FIELDS = ['search_queries', 'closest_work', 'already_done_test', 'remaining_contribution',
                  'unresolved_risks', 'final_search', 'closest_outside_library', 'library_web_crosscheck']


def empty(value):
    return value is None or (isinstance(value, (str, list, dict)) and len(value) == 0) or \
        (isinstance(value, str) and not value.strip())


def check(run):
    problems = []
    ideas_path = run / 'IDEAS.json'
    if not ideas_path.is_file():
        return ['IDEAS.json is missing']
    try:
        ideas = json.loads(ideas_path.read_text(encoding='utf-8'))
    except ValueError as exc:
        return [f'IDEAS.json is not valid JSON: {exc}']
    if not isinstance(ideas, list) or len(ideas) != 1:
        problems.append(f'IDEAS.json must be a JSON array of exactly 1 idea (found {type(ideas).__name__}'
                        f'{" of length " + str(len(ideas)) if isinstance(ideas, list) else ""})')
        if not isinstance(ideas, list) or not ideas:
            return problems
    idea = ideas[0]
    if not isinstance(idea, dict):
        return problems + ['the idea must be a JSON object']
    for field in IDEA_FIELDS:
        if empty(idea.get(field)):
            problems.append(f'idea field "{field}" is missing or empty')
    works = idea.get('previous_work')
    if isinstance(works, list):
        if len(works) < 3:
            problems.append(f'previous_work lists {len(works)} works; at least 3 are required')
        for i, work in enumerate(works, 1):
            if not isinstance(work, dict):
                problems.append(f'previous_work item {i} is not an object')
                continue
            missing = [f for f in WORK_FIELDS if empty(work.get(f))]
            if missing:
                problems.append(f'previous_work item {i} ({str(work.get("title"))[:60]}) lacks: {", ".join(missing)}')
    elif works is not None:
        problems.append('previous_work must be a list')
    novelty = idea.get('novelty_check')
    if isinstance(novelty, dict):
        missing = [f for f in NOVELTY_FIELDS if empty(novelty.get(f))]
        if missing:
            problems.append(f'novelty_check lacks: {", ".join(missing)}')
    elif novelty is not None:
        problems.append('novelty_check must be an object')
    for name in ('IDEA.md', 'SEARCH_LOG.md'):
        path = run / name
        if not path.is_file() or not path.read_text(encoding='utf-8', errors='replace').strip():
            problems.append(f'{name} is missing or empty')
    log = run / 'SEARCH_LOG.md'
    if log.is_file():
        text = log.read_text(encoding='utf-8', errors='replace').lower()
        for label, words in (('opening survey', ['opening survey']), ('final search', ['final search'])):
            if not any(w in text for w in words):
                problems.append(f'SEARCH_LOG.md has no "{label}" section')
    return problems


def main():
    if len(sys.argv) != 2:
        print(__doc__.strip())
        return 2
    run = Path(sys.argv[1])
    problems = check(run)
    if problems:
        print(f'{run}: {len(problems)} problem(s)')
        for p in problems:
            print(f'  - {p}')
        return 1
    idea = json.loads((run / 'IDEAS.json').read_text(encoding='utf-8'))[0]
    print(f'{run}: deliverables complete. Title: {idea.get("title")}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
