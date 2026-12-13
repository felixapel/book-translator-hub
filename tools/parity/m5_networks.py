"""M5 entrypoint network-list vectors observed from the frozen reference.

The reference ``docker-entrypoint.sh`` validates ``BT_TRUSTED_PROXIES`` and
``BT_IDENTITY_TRUSTED_PROXIES`` with an inline ``python3 -c`` one-liner; the
Rust image calls ``bth-candidate check-networks`` instead (ADR-024). This tool
runs the exact one-liner from the frozen entrypoint over synthetic values and
records its exit status (0 valid, 1 invalid). The candidate consumes the same
file in ``rust-runtime/crates/candidate/tests/production_contract.rs``.

    python -m tools.parity.m5_networks --record > tests/parity/fixtures/reference-m5-networks.json
    python -m tools.parity.m5_networks --check
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

from tools.parity.source import activate_reference, run_extractor

FIXTURE = Path(__file__).resolve().parents[2] / 'tests/parity/fixtures/reference-m5-networks.json'

VALUES = [
    '', ',', ' , ', ',,', '127.0.0.1/32', '127.0.0.1', '10.0.0.0/8,192.168.0.0/16',
    '10.0.0.1/8', '10.0.0.0/255.0.0.0', '10.0.0.0/0.255.255.255', '10.0.0.0/08',
    '10.0.0.0/33', '10.0.0.0/-1', '10.0.0.0/', '/8', '010.0.0.0/8', '10.0.0.256/8',
    '10.0.0', '10.0.0.0.0', ' 10.0.0.0/8', '10.0.0.0/8 ', '10.0.0.0/8, 192.168.0.0/16',
    '10.0.0.0/8,,192.168.0.0/16', '10.0.0.0/8,', ',10.0.0.0/8', '\t,10.0.0.0/8',
    ' ', '10.0.0.0/8, ', '10.0.0.0/8, ', '::1', '::1/128', '::/0',
    'fe80::/10', 'fe80::1%eth0', 'fe80::1%eth0/64', '[::1]', '::ffff:192.0.2.1/128',
    '2001:db8::/129', '2001:db8::/032', '2001:db8:::1', '2001:db8::1/ffff::',
    '1.2.3.4/255.255.255.0', '1.2.3.4/255.0.255.0', '0.0.0.0/0', '255.255.255.255/32',
    'localhost', 'example.com/8', '1.2.3.4/24/24', '1.2.3.4 /24', '1.2.3.4/ 24',
    '１.2.3.4', '1.2.3.٤', '10.0.0.0/٨', '1.2.3.4/+8', '+1.2.3.4',
    '1.2.3.4/8\n', '1_0.0.0.0/8', '1.2.3.4/0x8', '0x1.2.3.4', '127.1',
    '2001:db8::/64,10.0.0.0/8,127.0.0.1', 'a' * 64,
]


def extract():
    root = activate_reference()
    entrypoint = (root / 'docker-entrypoint.sh').read_text(encoding='utf-8')
    script = re.search(r"python3 -c '([^']+)' \"\$list_value\"", entrypoint).group(1)
    cases = []
    for value in VALUES:
        completed = subprocess.run(
            [sys.executable, '-c', script, value],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=10, check=False,
        )
        cases.append({'value': value, 'status': 0 if completed.returncode == 0 else 1})
    return {'script': script, 'cases': cases}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--record', action='store_true')
    mode.add_argument('--check', action='store_true')
    mode.add_argument('--extract', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.extract:
        print(json.dumps(extract(), ensure_ascii=False, sort_keys=True))
        return
    observed = run_extractor('tools.parity.m5_networks')
    if args.record:
        print(json.dumps(observed, ensure_ascii=False, indent=1, sort_keys=True))
        return
    if json.loads(FIXTURE.read_text(encoding='utf-8')) != observed:
        sys.exit('reference M5 network vectors differ from the frozen fixture')
    print(f"reference M5 network vectors match the frozen fixture ({len(observed['cases'])} cases)")


if __name__ == '__main__':
    main()
