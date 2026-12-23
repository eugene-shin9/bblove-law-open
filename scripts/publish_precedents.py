#!/usr/bin/env python3
"""Shared immutable publication sequence, invoked only after scan and attestation.

No call occurs on import. The workflow supplies the already scanned/attested directory.
"""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))


def public_release(tag, execute=subprocess.run, cleanup=False):
    path = 'repos/{owner}/{repo}/releases'
    response = execute(['gh', 'api', '--paginate', '--slurp', path + '?per_page=100'],
                       check=True, capture_output=True)
    matches = [r for page in json.loads(response.stdout) for r in page if r['tag_name'] == tag]
    if any(not r['draft'] for r in matches):
        return True
    if cleanup:
        for row in matches:
            if row['draft'] is not True or type(row['id']) is not int:
                raise ValueError('INVALID_DRAFT')
            execute(['gh', 'api', '--method', 'DELETE', path + '/' + str(row['id'])],
                    check=True, capture_output=True)
    return False



def publish(directory, tag, title, commit, execute=subprocess.run):
    directory = Path(directory)
    info = json.loads((directory / 'release-info.json').read_text())
    kind = info.get('kind')
    pattern = {'committee-summary-raw': r'decc-[0-9]{8}', 'precedent-summary-raw': r'prec-[0-9]{8}(?:-partial-(?:prec|ntsCgmExpc|ttSpecialDecc)(?:-(?:prec|ntsCgmExpc|ttSpecialDecc))*)?',
               'precedent-fulltext-raw': r'prec-fulltext-[0-9]{8}-r[0-9]+-a[0-9]+'}.get(kind)
    if not pattern or not re.fullmatch(pattern, tag) or info.get('format_version') != (2 if kind == 'precedent-fulltext-raw' else 1):
        raise ValueError('RELEASE_CONTRACT_INVALID')
    if kind == 'precedent-fulltext-raw' and (info.get('delta') is not True or not tag.startswith('prec-fulltext-'+str(info.get('collected_date'))+'-')):
        raise ValueError('RELEASE_CONTRACT_INVALID')
    files = sorted(str(p) for p in directory.iterdir() if p.is_file())
    if not (directory / 'SHA256SUMS').is_file():
        raise ValueError('RELEASE_SUMS_MISSING')
    if public_release(tag, execute, cleanup=True):
        # A matching name does not certify the payload that was just built.
        raise ValueError('PUBLIC_TAG_ALREADY_EXISTS')
    notes = 'law.go.kr DRF; ' + kind + '; verify release-info.json, SHA256SUMS and build provenance. Third-party materials: links only.'
    for args in [
        ['gh', 'release', 'create', tag, '--draft', '--target', commit, '--latest=false', '--title', title, '--notes', notes],
        ['gh', 'release', 'upload', tag, *files],
        ['gh', 'release', 'edit', tag, '--draft=false', '--latest=false'],
    ]:
        execute(args, check=True, capture_output=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--directory', type=Path, required=True)
    ap.add_argument('--tag', required=True)
    ap.add_argument('--title', required=True)
    ap.add_argument('--commit', required=True)
    a = ap.parse_args()
    publish(a.directory, a.tag, a.title, a.commit)


if __name__ == '__main__':
    main()
