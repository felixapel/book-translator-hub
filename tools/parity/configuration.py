"""Fresh-process runtime configuration observations; no external traffic."""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from tools.parity.source import ROOT, activate_reference, extraction_environment, reference_source

MODULES = ('server', 'translator', 'cache', 'glossary', 'feedback')


def numeric_settings(root=ROOT):
    """Identify literal numeric environment readers in frozen runtime modules."""
    result = {}
    for module in MODULES:
        tree = ast.parse((root / f'{module}.py').read_text())
        for node in tree.body:
            if not isinstance(node, ast.Assign) or len(node.targets) != 1:
                continue
            target, call = node.targets[0], node.value
            if (isinstance(target, ast.Name) and isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Name)
                    and call.func.id in ('env_int', 'env_float', '_positive_int_env')):
                name = ast.literal_eval(call.args[0])
                result[name] = {'module': module, 'attribute': target.id}
    return result


def fixture_environment(directory, overrides, reference):
    env = extraction_environment(directory, reference)
    env.update({'BT_API_TOKEN': 'fixture-only-token', 'BT_CACHE_DIR': str(directory),
                'DB_PATH': str(Path(directory) / 'translations.db')})
    for name, value in overrides.items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value
    return env


def extract():
    # This private child entrypoint must never import the server against a
    # caller's ordinary deployment environment.
    directory = Path.cwd()
    reference = Path(os.environ.get('BTH_PARITY_REFERENCE_ROOT', '/nonexistent'))
    if (not directory.name.startswith('bth-config-') or
            not any(dict(os.environ) == fixture_environment(directory, overrides, reference)
                    for _name, overrides, _expected in cases(reference))):
        raise RuntimeError('configuration extraction requires the isolated fixture environment')
    activate_reference()
    import importlib
    try:
        import server
        import translator
    except ValueError as exc:
        return {'accepted': False, 'error_type': type(exc).__name__, 'diagnostic': str(exc)}
    values = {
        name: getattr(importlib.import_module(spec['module']), spec['attribute'])
        for name, spec in numeric_settings(reference).items()
    }
    primary = translator._get_primary()
    return {
        'accepted': True, 'numeric': values,
        'stream_total_deadline_seconds': server.BT_STREAM_TOTAL_DEADLINE_SECONDS,
        'auth_mode': server.AUTHENTICATOR.mode,
        'allowed_origins': sorted(server.ALLOWED_ORIGINS),
        'local_url': translator.LOCAL_BACKEND_URL,
        'primary': {'provider': primary.name, 'model': primary.model, 'protocol': primary.api_type},
        'policy': translator.provider_policy(),
        'trust_proxy': server.BT_TRUST_PROXY,
        'trusted_proxies': sorted(str(network) for network in server.BT_TRUSTED_PROXIES),
        'trusted_proxy_host': server.BT_TRUSTED_PROXY_HOST,
        'languages': sorted(server.VALID_LANGUAGES),
    }


def cases(reference=ROOT):
    yield 'defaults', {}, True
    for name in sorted(numeric_settings(reference)):
        yield f'{name}-invalid-number', {name: 'not-a-number'}, False
    yield 'adaptive-batching', {
        'BT_BATCH_SIZE': '3', 'BT_MAX_BATCH_PARAGRAPHS': '9', 'BT_REQUEST_MAX_ATTEMPTS': '3',
        'BT_BATCH_SOURCE_TOKEN_BUDGET': '250', 'BT_CONTEXT_WINDOW': '2',
    }, True
    yield 'batch-size-over-limit', {'BT_BATCH_SIZE': '51'}, False
    yield 'batch-size-over-api-limit', {'BT_BATCH_SIZE': '6', 'BT_MAX_BATCH_PARAGRAPHS': '5'}, False
    yield 'attempt-budget-too-low', {'BT_REQUEST_MAX_ATTEMPTS': '1'}, False
    yield 'deadline-derived', {'BT_REQUEST_DEADLINE_SECONDS': '12.5'}, True
    yield 'zero-queue-timeout', {'BT_UPSTREAM_QUEUE_TIMEOUT': '0'}, False
    yield 'zero-cache-cap', {'BT_CACHE_MAX_ENTRIES': '0'}, False
    yield 'export-count-over-limit', {'BT_MAX_EXPORT_PARAGRAPHS': '5001'}, False
    yield 'export-title-over-limit', {'BT_MAX_EXPORT_TITLE_CHARS': '501'}, False
    yield 'export-total-under-limit', {'BT_MAX_EXPORT_TOTAL_CHARS': '1023'}, False
    yield 'origin-list', {'BT_ALLOWED_ORIGINS': 'https://one.example.test,https://two.example.test'}, True
    yield 'origin-list-malformed', {'BT_ALLOWED_ORIGINS': 'not-an-origin'}, False
    yield 'trust-proxy-default-explicit', {'BT_TRUST_PROXY': 'false'}, True
    yield 'trusted-proxy-list', {'BT_TRUSTED_PROXIES': '127.0.0.1/32,::1/128'}, True
    yield 'trusted-proxy-host', {'BT_TRUSTED_PROXY_HOST': 'localhost'}, True
    yield 'fallback-remote', {'LLM_FALLBACK_PROVIDER': 'openai',
                              'LLM_FALLBACK_MODEL': 'synthetic-fallback-model',
                              'LLM_FALLBACK_API_KEY': 'fixture-only-token'}, True
    yield 'fallback-missing-model', {'LLM_FALLBACK_PROVIDER': 'openai'}, False
    yield 'fallback-duplicate-primary', {'LLM_FALLBACK_PROVIDER': 'local',
                                         'LLM_FALLBACK_MODEL': 'gemma4-12b'}, False
    yield 'custom-missing-credential', {'LLM_PROVIDER': 'openai-compatible',
                                        'LLM_CUSTOM_ENDPOINT': 'https://provider.example.test/v1/chat/completions'}, False
    yield 'unsupported-provider', {'LLM_PROVIDER': 'not-a-provider'}, False
    yield 'blank-model', {'LLM_MODEL': ''}, False
    yield 'missing-operator-token', {'BT_API_TOKEN': None}, False
    aliases = ('BT_LOCAL_URL', 'LOCAL_LLM_URL', 'LOCAL_URL', 'VLLM_URL', 'OLLAMA_URL')
    for index, alias in enumerate(aliases):
        yield f'local-alias-{alias}', {alias: f'http://127.0.0.1:{10000 + index}/v1/chat/completions'}, True
    yield 'local-alias-blank-fallthrough', {
        'BT_LOCAL_URL': '', 'LOCAL_LLM_URL': 'http://127.0.0.1:10001/v1/chat/completions',
    }, True
    yield 'local-alias-precedence', {
        alias: f'http://127.0.0.1:{10000 + index}/v1/chat/completions'
        for index, alias in enumerate(aliases)
    }, True


def observe():
    observations = []
    with reference_source() as reference:
        for case_id, overrides, accepted in cases(reference):
            with tempfile.TemporaryDirectory(prefix='bth-config-') as directory:
                env = fixture_environment(directory, overrides, reference)
                raw = subprocess.check_output([sys.executable, '-m', 'tools.parity.configuration', '--extract'],
                                              cwd=directory, env=env, timeout=15)
                result = json.loads(raw)
                if result['accepted'] != accepted:
                    raise AssertionError(f'{case_id}: unexpected startup result {result}')
                recorded = {name: '<synthetic credential>' if name.endswith('_API_KEY') and value else value
                            for name, value in overrides.items()}
                observations.append({'id': case_id, 'environment_overrides': recorded, 'result': result})
        return {'numeric_readers': numeric_settings(reference), 'cases': observations}


if __name__ == '__main__':
    if sys.version_info[:2] != (3, 11):
        raise RuntimeError('reference requires Python 3.11')
    print(json.dumps(extract() if sys.argv[1:] == ['--extract'] else observe(),
                     ensure_ascii=False, indent=2, sort_keys=True))
