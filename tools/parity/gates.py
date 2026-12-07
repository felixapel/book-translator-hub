"""Extract case identities from Playwright --list JSON, not a test report."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from tools.parity.source import ROOT

FIXTURE = ROOT / 'tests/parity/fixtures/reference-gates.json'


def browser_cases(report):
    result = []
    def visit(suite, parents=()):
        path = (*parents, suite['title'])
        for spec in suite.get('specs', ()):
            for test in spec['tests']:
                result.append({
                    'file': spec['file'],
                    'title_path': [*path, spec['title']],
                    'project': test['projectName'],
                })
        for child in suite.get('suites', ()):
            visit(child, path)
    for suite in report['suites']:
        visit(suite)
    return sorted(result, key=lambda item: (item['file'], item['title_path'], item['project']))


def validate(report):
    expected = json.loads(FIXTURE.read_text())
    if browser_cases(report) != expected['browser_cases']:
        raise ValueError('browser case identity list differs from pinned reference')
    for gate in expected['other_gates']:
        if not gate['milestone'] or not gate['lane'] or not (ROOT / gate['source']).is_file():
            raise ValueError('gate source or ownership missing')
    return len(expected['browser_cases'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('playwright_list_json', type=Path)
    args = parser.parse_args()
    print(f'{validate(json.loads(args.playwright_list_json.read_text()))} browser cases classified')
