"""Inventory literal config references and explicitly assign remaining qualification."""
from __future__ import annotations

import ast
from collections import defaultdict
import json
import re
from tools.parity.source import ROOT, reference_source

FIXTURES = ROOT / 'tests/parity/fixtures'
NAME = re.compile(r'(?:BT_[A-Z0-9_]+|LLM_[A-Z0-9_]+|(?:CWA|KAVITA|LOCAL|VLLM|OLLAMA|CALIBRE)_[A-Z0-9_]+|DB_PATH|PORT|API_PORT|PROXY_PORT)')

# Shared settings have a first-use gate distinct from the full profile/parser
# qualification. These overrides take precedence over source-file ownership.
SHELL = frozenset('''API_PORT PORT BT_API_PORT BT_ALLOWED_ORIGINS BT_API_TOKEN
BT_AUTH_MODE BT_ALLOW_INSECURE_AUTH BT_AUTH_MAX_INFLIGHT_PER_CLIENT
BT_AUTH_RATE_LIMIT_PER_MINUTE BT_CACHE_DIR BT_CACHE_SCOPE_MAX_CHARS
BT_MAX_BATCH_PARAGRAPHS BT_MAX_CONTENT_LENGTH BT_MAX_PARAGRAPH_CHARS
BT_MAX_UPSTREAM_INFLIGHT BT_UPSTREAM_QUEUE_TIMEOUT BT_REQUEST_DEADLINE_SECONDS
BT_PUBLIC_ORIGIN BT_RATE_LIMIT_MAX_CLIENTS BT_RATE_LIMIT_PER_MINUTE
BT_RATE_LIMIT_RETRY_AFTER BT_TRUSTED_PROXIES BT_TRUSTED_PROXY_HOST BT_TRUST_PROXY'''.split())
STORAGE = frozenset('''DB_PATH BT_SESSION_KEY_PATH BT_CACHE_OPERATOR_GROUP_ACCESS
BT_CACHE_HARDEN_EXISTING_DIR BT_MAX_EXPORT_PARAGRAPHS BT_MAX_EXPORT_TITLE_CHARS
BT_MAX_EXPORT_TOTAL_CHARS'''.split())
ARTIFACT_CONFIG = frozenset('''DB_PATH BT_CACHE_DIR BT_SESSION_KEY_PATH
BT_CACHE_OPERATOR_GROUP_ACCESS BT_CACHE_HARDEN_EXISTING_DIR'''.split())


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
    coverage = defaultdict(lambda: defaultdict(set))
    for fixture, field in (
        ('reference-configuration.json', 'environment_overrides'),
        ('reference-profiles.json', 'environment'),
        ('reference-identities.json', 'environment_overrides'),
    ):
        corpus = json.loads((FIXTURES / fixture).read_text())
        for case in corpus['cases']:
            reference = f'{fixture}#{case.get("family", "") + "/" if case.get("family") else ""}{case["id"]}'
            for name in case[field]:
                evidence[name].add(reference)
                result = case.get('result', {})
                if 'accepted' in result:
                    coverage[name]['accepted' if result['accepted'] else 'rejected'].add(reference)
                if result.get('accepted'):
                    coverage[name]['normalization'].add(reference)
                if 'alias' in case['id'] or 'precedence' in case['id']:
                    coverage[name]['alias'].add(reference)
                if len(case[field]) > 1:
                    coverage[name]['constraint'].add(reference)
        for name in corpus.get('numeric_readers', {}):
            evidence[name].add(f'{fixture}#defaults')
            coverage[name]['default'].add(f'{fixture}#defaults')
    for case in json.loads((FIXTURES / 'reference-admission.json').read_text())['cases']:
        for name in case.get('settings', {}):
            evidence[name].add(f'reference-admission.json#{case["id"]}')
    for name in ARTIFACT_CONFIG:
        evidence[name].add('reference-data-modes.json#cases')
    for name in ('BT_AUTH_MAX_INFLIGHT_PER_CLIENT', 'BT_RATE_LIMIT_MAX_CLIENTS'):
        evidence[name].add('reference-m1-logic.json#auth_reservation')
    evidence['BT_RATE_LIMIT_PER_MINUTE'].add('reference-m1-logic.json#response_metrics')
    for case in json.loads((FIXTURES / 'reference-m1-shell.json').read_text())['ports']:
        for name in case['environment']:
            reference = f'reference-m1-shell.json#ports/{case["id"]}'
            evidence[name].add(reference)
            coverage[name]['accepted' if case['exit_code'] == 0 else 'rejected'].add(reference)
            if case['exit_code'] == 0:
                coverage[name]['normalization'].add(reference)
            if 'precedence' in case['id'] or 'fallback' in case['id']:
                coverage[name]['alias'].add(reference)
    for name in ('BT_API_TOKEN', 'BT_AUTH_MODE', 'BT_ALLOWED_ORIGINS', 'BT_CACHE_DIR', 'DB_PATH'):
        evidence[name].add('reference-http.json (launch fixture environment)')
    def gate(name, entries):
        paths = {item['source'] for item in entries}
        if name in STORAGE:
            return 'M2'
        if name in SHELL and name not in ('BT_AUTH_MODE', 'BT_API_TOKEN', 'BT_ALLOW_INSECURE_AUTH', 'BT_PUBLIC_ORIGIN'):
            return 'M1'
        if paths <= {'.env.hub.example'}:
            return 'M5'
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
    def first_use(name, entries):
        if name in SHELL:
            return 'M1'
        if name in STORAGE:
            return 'M2'
        return gate(name, entries).split('/')[0]

    def dimensions(name, entries):
        default_sources = sorted({f'{item["source"]}:{item["line"]}' for item in entries if 'default_expression' in item})
        return {dimension: {
            'status': ('case-linked; per-setting equivalence pending' if coverage[name][dimension]
                       else 'source-inventoried; fixture pending' if dimension == 'default' and default_sources
                       else 'unresolved or not applicable; review before first use'),
            'case_references': sorted(coverage[name][dimension]),
            **({'source_references': default_sources} if dimension == 'default' else {}),
        } for dimension in ('default', 'accepted', 'rejected', 'alias', 'normalization', 'constraint')}

    return {
        'scope': 'literal source references and documented example names; dynamic reader prefixes use profile fixtures and source-family inventory; BTCTL_* is operator-only and explicitly excluded here (M4.5/M6a operator config gate)',
        'coverage_note': 'Case links inventory participation, not proof that an individual setting was varied or independently accepted/rejected; unresolved applicability and assertions remain due before first use.',
        'variables': [{
            'name': name, 'source_references': sorted(entries, key=lambda x: (x['source'], x['line'], x['callee'])),
            'explicit_case_references': sorted(evidence.get(name, ())),
            'coverage': dimensions(name, entries),
            'first_required': first_use(name, entries),
            'remaining_qualification': gate(name, entries),
        } for name, entries in sorted(sources.items())],
    }


if __name__ == '__main__':
    print(json.dumps(observe(), ensure_ascii=False, indent=2, sort_keys=True))
