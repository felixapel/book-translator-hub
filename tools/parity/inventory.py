"""Audit that the checked-in v2 case inventory has not silently lost tests."""
from __future__ import annotations

import argparse
import ast
import csv
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from tools.parity.source import reference_source

ROOT = Path(__file__).resolve().parents[2]
LEDGER = ROOT / 'tests/parity/fixtures/reference-test-ledger.csv'
CATEGORIES = {'pure-golden-vector', 'portable-integration', 'python-reference-only', 'replacement-required'}
FIRST_USE = LEDGER.with_name('reference-first-use.json')
M1_CASES = tuple(json.loads(FIRST_USE.read_text())['M1'])
MILESTONES = ('M1', 'M2', 'M3', 'M4', 'M4.5', 'M5', 'M6a', 'M7', 'M6b')


def unit_cases(root):
    """Static identities: one row per unittest method, not assertion/subtest."""
    for path in sorted((root / 'tests/python').glob('test_*.py')):
        syntax = ast.parse(path.read_text())
        module = path.relative_to(root).as_posix()
        for cls in syntax.body:
            if isinstance(cls, ast.ClassDef):
                for method in cls.body:
                    if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)) and method.name.startswith('test_'):
                        yield f'{module}::{cls.name}.{method.name}'


def script_cases(path, module):
    """Runtime expansion is important: script checks include looped labels."""
    for line in path.read_text().splitlines():
        if line.startswith('FAIL - '):
            raise ValueError(f'failed script check in {module}')
        if line.startswith('PASS - '):
            yield f'{module}::{line.split(" - ", 1)[1]}'


def verify_m1_reference_units():
    """Run the original first-use assertions from the frozen tree.

    This is retained Python reference evidence, not a portable extraction.
    Script-style cases are covered by validate(run_scripts=True).
    """
    grouped = {}
    for case in M1_CASES:
        module, identity = case.split('::', 1)
        if module in ('tests/python/test_translation.py', 'tests/python/test_hardening.py'):
            continue
        qualified = module.removesuffix('.py').replace('/', '.')
        grouped.setdefault(qualified, []).append(f'{qualified}.{identity}')
    count = 0
    with reference_source() as root, tempfile.TemporaryDirectory(prefix='bth-m1-first-use-') as directory:
        env = {'PATH': os.defpath, 'HOME': directory, 'LANG': 'C.UTF-8',
               'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONPATH': str(root)}
        for names in grouped.values():
            subprocess.run([sys.executable, '-B', '-m', 'unittest', *names],
                           cwd=root, env=env, check=True, timeout=90)
            count += len(names)
    return count


def validate(translation_log=None, hardening_log=None, *, run_scripts=False):
    with LEDGER.open(newline='') as file:
        rows = list(csv.DictReader(file))
    case_ids = [row['case'] for row in rows]
    if len(set(case_ids)) != len(case_ids):
        raise ValueError('duplicate case in parity ledger')
    if any(row['category'] not in CATEGORIES or not row['milestone'] or not row['evidence_or_replacement'] or not row['reference_fixture']
           or row.get('first_required') not in MILESTONES
           for row in rows):
        raise ValueError('unclassified parity case')
    gates = json.loads(FIRST_USE.read_text())
    overrides = {}
    for gate in ('M1', 'M2'):
        for case in gates[gate]:
            if case in overrides or case not in case_ids:
                raise ValueError(f'invalid first-use case: {case}')
            overrides[case] = gate
    for row in rows:
        expected = overrides.get(row['case'], row['milestone'].split('/')[0])
        if row['first_required'] != expected:
            raise ValueError(f'inconsistent first-use gate: {row["case"]}')
    saved_unit = {case for case in case_ids if
                  not case.startswith(('tests/python/test_translation.py::', 'tests/python/test_hardening.py::'))}
    with reference_source() as root:
        if saved_unit != set(unit_cases(root)):
            raise ValueError('unit test inventory differs from pinned reference')
        if run_scripts:
            if translation_log is not None or hardening_log is not None:
                raise ValueError('choose frozen script execution or supplied logs')
            with tempfile.TemporaryDirectory(prefix='bth-inventory-') as directory:
                for module in ('test_translation', 'test_hardening'):
                    log = Path(directory) / f'{module}.log'
                    env = {'PATH': os.defpath, 'HOME': directory, 'LANG': 'C.UTF-8',
                           'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONPATH': str(root)}
                    with log.open('w') as output:
                        subprocess.run([sys.executable, '-B', '-m', 'tests.python.' + module],
                                       cwd=root, env=env, stdout=output, stderr=subprocess.STDOUT,
                                       check=True, timeout=90)
                    identity = f'tests/python/{module}.py'
                    expected = {case for case in case_ids if case.startswith(identity + '::')}
                    if expected != set(script_cases(log, identity)):
                        raise ValueError(f'script check inventory differs for {identity}')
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
    parser.add_argument('--run-scripts', action='store_true', help='execute both frozen synthetic script gates')
    args = parser.parse_args()
    print(f'{validate(args.translation_log, args.hardening_log, run_scripts=args.run_scripts)} classified reference cases')
