"""Audit that the checked-in v2 case inventory has not silently lost tests."""
from __future__ import annotations

import argparse
import ast
import csv
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LEDGER = ROOT / 'tests/parity/fixtures/reference-test-ledger.csv'
CATEGORIES = {'pure-golden-vector', 'portable-integration', 'python-reference-only', 'replacement-required'}


def unit_cases():
    """Static identities: one row per unittest method, not assertion/subtest."""
    for path in sorted((ROOT / 'tests/python').glob('test_*.py')):
        syntax = ast.parse(path.read_text())
        module = path.relative_to(ROOT).as_posix()
        for cls in syntax.body:
            if isinstance(cls, ast.ClassDef):
                for method in cls.body:
                    if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)) and method.name.startswith('test_'):
                        yield f'{module}::{cls.name}.{method.name}'


def script_cases(path, module):
    """Runtime expansion is important: script checks include looped labels."""
    for line in path.read_text().splitlines():
        if line.startswith(('PASS - ', 'FAIL - ')):
            yield f'{module}::{line.split(" - ", 1)[1]}'


def validate(translation_log=None, hardening_log=None):
    with LEDGER.open(newline='') as file:
        rows = list(csv.DictReader(file))
    case_ids = [row['case'] for row in rows]
    if len(set(case_ids)) != len(case_ids):
        raise ValueError('duplicate case in parity ledger')
    if any(row['category'] not in CATEGORIES or not row['milestone'] or not row['evidence_or_replacement'] or not row['reference_fixture']
           for row in rows):
        raise ValueError('unclassified parity case')
    saved_unit = {case for case in case_ids if
                  not case.startswith(('tests/python/test_translation.py::', 'tests/python/test_hardening.py::'))}
    if saved_unit != set(unit_cases()):
        raise ValueError('unit test inventory differs from pinned reference')
    for path, module in (
        (translation_log, 'tests/python/test_translation.py'),
        (hardening_log, 'tests/python/test_hardening.py'),
    ):
        if path is not None:
            expected = {case for case in case_ids if case.startswith(module + '::')}
            if expected != set(script_cases(path, module)):
                raise ValueError(f'script check inventory differs for {module}')
    return len(rows)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--translation-log', type=Path)
    parser.add_argument('--hardening-log', type=Path)
    args = parser.parse_args()
    print(f'{validate(args.translation_log, args.hardening_log)} classified reference cases')
