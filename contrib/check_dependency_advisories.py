#!/usr/bin/env python3
"""Check exact deterministic-build pins against OSV before making a release."""

import argparse
from datetime import date
import email.parser
import json
from pathlib import Path
import re
import sys
from urllib.error import URLError
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parent.parent
API = "https://api.osv.dev/v1"
PIN = re.compile(r'^([A-Za-z0-9_.-]+)==([^\s;]+)(?:;\s*python_version\s*(<|>=)\s*"([0-9.]+)")?')


def query(path, payload):
    request = Request(
        API + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Content-Type": "application/json", "User-Agent": "FactWallet-security-check"}
        if payload is not None else {"User-Agent": "FactWallet-security-check"},
    )
    with urlopen(request, timeout=30) as response:
        return json.load(response)


def inventory(python_version):
    packages = {}
    target = tuple(map(int, python_version.split('.')))
    for file in sorted((ROOT / 'contrib/deterministic-build').glob('requirements*.txt')):
        for line in file.read_text().splitlines():
            match = PIN.match(line)
            if not match:
                continue
            name, version, op, marker_version = match.groups()
            if op:
                boundary = tuple(map(int, marker_version.split('.')))
                if not (target < boundary if op == '<' else target >= boundary):
                    continue
            key = (re.sub(r'[-_.]+', '-', name).lower(), version)
            packages.setdefault(key, set()).add(str(file.relative_to(ROOT)))
    bundled = ROOT / 'packages'
    if bundled.exists():
        for pattern in ('*.dist-info/METADATA', '*.egg-info/PKG-INFO'):
            for file in bundled.glob(pattern):
                metadata = email.parser.Parser().parsestr(file.read_text())
                key = (re.sub(r'[-_.]+', '-', metadata['Name']).lower(), metadata['Version'])
                packages.setdefault(key, set()).add(str(file.relative_to(ROOT)))
    return packages


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--python-version', default=f'{sys.version_info.major}.{sys.version_info.minor}')
    args = parser.parse_args()
    exceptions = json.loads((ROOT / 'contrib/security-advisory-exceptions.json').read_text())
    active = {(entry['package'], entry['version'], entry['id']): entry for entry in exceptions}
    packages = inventory(args.python_version)
    keys = sorted(packages)
    if not keys:
        print('No pinned packages found; advisory check cannot pass.', file=sys.stderr)
        return 2
    results = query('/querybatch', {'queries': [
        {'package': {'ecosystem': 'PyPI', 'name': name}, 'version': version}
        for name, version in keys
    ]})['results']
    if len(results) != len(keys):
        print('OSV returned an incomplete advisory response.', file=sys.stderr)
        return 2
    failures = []
    allowed = []
    seen = set()
    for (name, version), result in zip(keys, results):
        if result.get('error') or result.get('next_page_token'):
            print(f'OSV returned incomplete results for {name} {version}.', file=sys.stderr)
            return 2
        for match in result.get('vulns', []):
            details = query('/vulns/' + match['id'], None)
            if details.get('withdrawn'):
                continue
            advisory = next((alias for alias in [details['id'], *details.get('aliases', [])]
                             if alias.startswith('GHSA-')), details['id'])
            key = (name, version, advisory)
            if key in seen:
                continue
            seen.add(key)
            exception = active.get(key)
            if (exception and exception.get('python_version') in (None, args.python_version)
                    and date.fromisoformat(exception['review_by']) >= date.today()):
                allowed.append(key)
            else:
                failures.append((key, sorted(packages[name, version])))
    for key in allowed:
        print('EXCEPTION', *key)
    for key, sources in failures:
        print('VULNERABLE', *key, 'in', ', '.join(sources))
    print(f'Checked {len(keys)} exact package/version pairs for Python {args.python_version}.')
    return 1 if failures else 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except URLError as error:
        print(f'Cannot query OSV: {error}', file=sys.stderr)
        sys.exit(2)
