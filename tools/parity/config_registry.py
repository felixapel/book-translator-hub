"""Inventory literal config references and explicitly assign remaining qualification."""
from __future__ import annotations

import ast
from collections import defaultdict
import json
import re
from tools.parity.source import ROOT, reference_source

FIXTURES = ROOT / 'tests/parity/fixtures'
NAME = re.compile(r'(?:BT_[A-Z0-9_]+|LLM_[A-Z0-9_]+|(?:CWA|KAVITA|LOCAL|VLLM|OLLAMA)_[A-Z0-9_]+|DB_PATH|PORT|API_PORT|PROXY_PORT)')


def observe():
    sources = defaultdict(list)
    with reference_source() as root:
        manifest = json.loads((FIXTURES / 'reference-source.json').read_text())
        for relative in manifest['sha256']:
            if not relative.endswith('.py') or relative.startswith('tests/'):
                continue
            tree = ast.parse((root / relative).read_text())
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                callee = ast.unparse(node.func)
                for index, argument in enumerate(node.args):
                    if not isinstance(argument, ast.Constant) or not isinstance(argument.value, str) or not NAME.fullmatch(argument.value):
                        continue
                    entry = {'source': relative, 'line': node.lineno, 'callee': callee}
                    if index == 0 and len(node.args) >= 2 and (
                            callee.endswith('.get') or callee.endswith('getenv') or
                            callee in ('env_int', 'env_float', '_positive_int_env')):
                        entry['default_expression'] = ast.unparse(node.args[1])
                    sources[argument.value].append(entry)
        for relative in ('.env.example', '.env.hub.example'):
            for number, line in enumerate((root / relative).read_text().splitlines(), 1):
                name, sep, _value = line.partition('=')
                if sep and NAME.fullmatch(name):
                    sources[name].append({'source': relative, 'line': number, 'callee': 'documented example'})
        for relative in ('docker-entrypoint.sh', 'btctl'):
            for number, line in enumerate((root / relative).read_text().splitlines(), 1):
                for name in set(re.findall(r'\$\{?([A-Z][A-Z0-9_]*)', line)):
                    if NAME.fullmatch(name):
                        sources[name].append({'source': relative, 'line': number, 'callee': 'shell reference'})

    evidence = defaultdict(set)
    for fixture, field in (
        ('reference-configuration.json', 'environment_overrides'),
        ('reference-profiles.json', 'environment'),
        ('reference-identities.json', 'environment_overrides'),
    ):
        corpus = json.loads((FIXTURES / fixture).read_text())
        for case in corpus['cases']:
            for name in case[field]:
                evidence[name].add(f'{fixture}#{case["id"]}')
        for name in corpus.get('numeric_readers', {}):
            evidence[name].add(f'{fixture}#defaults')
    def gate(name, entries):
        paths = {item['source'] for item in entries}
        if any(path in ('auth.py', 'reader_session.py') for path in paths):
            return 'M4'
        if name.startswith('LLM_') or 'translator.py' in paths:
            return 'M3'
        if any(path in ('cache.py', 'glossary.py', 'feedback.py') for path in paths):
            return 'M2'
        if any(path.startswith('btctl') for path in paths):
            return 'M4.5/M6a'
        if 'hub_runtime.py' in paths or 'docker-entrypoint.sh' in paths or any(path.startswith('proxy/') for path in paths):
            return 'M5'
        return 'M1'
    return {
        'scope': 'literal source references and documented example names; dynamic reader prefixes use profile fixtures and source-family inventory',
        'variables': [{
            'name': name, 'source_references': sorted(entries, key=lambda x: (x['source'], x['line'], x['callee'])),
            'explicit_case_references': sorted(evidence.get(name, ())),
            'remaining_qualification': gate(name, entries),
        } for name, entries in sorted(sources.items())],
    }


if __name__ == '__main__':
    print(json.dumps(observe(), ensure_ascii=False, indent=2, sort_keys=True))
