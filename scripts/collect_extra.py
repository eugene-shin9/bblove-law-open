#!/usr/bin/env python3
"""Collect, package and report the two extra DRF catalogs."""
import argparse
from datetime import datetime
import hashlib
import os
from pathlib import Path
from shutil import copyfileobj
import sys
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from bblove_committee_release import EXCLUSION_HALT_PERCENT, record_bytes
from bblove_extra_collect import SCHEMAS, Checkpoint, collect, extra_daily_ceiling
from bblove_law_all import (Client, collector_daily_calls, finish_daily_calls,
                            save, stamp, write_outputs)
from bblove_storage import strict_json


def summaries(out):
    rows = {}
    for target in SCHEMAS:
        row = Checkpoint(out, target).counts()
        usable = row['received'] + row['excluded']
        halted = 100 * row['excluded'] > EXCLUSION_HALT_PERCENT * usable
        rows[target] = dict(row, halted=halted, complete=row['remaining'] == row['failed'] == 0 and not halted)
    return rows


def sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def write_bundle(checkpoint, path, scan_path):
    # Keep the normalized stream available for the credential scan before uploading the ZIP.
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as bundle, scan_path.open('w+b') as records:
        for sid in checkpoint.ids:
            if not checkpoint.raw_path(sid).is_file():
                continue
            raw, normalized = checkpoint.read(sid)
            bundle.writestr(f'raw/{sid}.json', raw)
            records.write(record_bytes(normalized) + b'\n')
        records.seek(0)
        with bundle.open('records.jsonl', 'w', force_zip64=True) as dest:
            copyfileobj(records, dest)
        return len(bundle.namelist()) - 1


def package(out, dest, scan_dir):
    rows = summaries(out)
    published = out / 'published.json'
    if published.exists() and strict_json(published.read_bytes()) == rows:
        return
    available = [target for target, row in rows.items() if row['received'] and not row['halted']]
    complete = all(row['complete'] for row in rows.values())
    if not available and not complete:
        return
    scan_dir.mkdir(parents=True, exist_ok=False)
    dest.mkdir(parents=True, exist_ok=False)
    manifest = {'kind': 'extra-raw', 'format_version': 1, 'collected_at': stamp(),
                'complete': complete, 'targets': rows}
    for target in available:
        path = dest / f'{target}.zip'
        count = write_bundle(Checkpoint(out, target), path, scan_dir / f'{target}.jsonl')
        if count != rows[target]['received'] or path.stat().st_size >= 2 * 1024**3:
            raise ValueError('EXTRA_RELEASE_BUNDLE_INVALID')
        rows[target] = dict(rows[target], file=path.name, count=count, sha256=sha256(path))
    save(dest / 'manifest.json', manifest)
    verify(dest)
    return manifest


def verify(dest):
    manifest = strict_json((dest / 'manifest.json').read_bytes())
    if (manifest['kind'] != 'extra-raw' or manifest['format_version'] != 1
            or set(manifest['targets']) != set(SCHEMAS)
            or datetime.fromisoformat(manifest['collected_at']).tzinfo is None
            or manifest['complete'] is not all(row['complete'] for row in manifest['targets'].values())):
        raise ValueError('EXTRA_RELEASE_MANIFEST_INVALID')
    expected = {'manifest.json'}
    for target, row in manifest['targets'].items():
        if any(type(row[key]) is not int or row[key] < 0 for key in ('listed', 'received', 'failed', 'excluded')):
            raise ValueError('EXTRA_RELEASE_COUNTS_INVALID')
        received, failed, excluded = (row[key] for key in ('received', 'failed', 'excluded'))
        total, remaining = row['total'], row['remaining']
        halted = 100 * excluded > EXCLUSION_HALT_PERCENT * (received + excluded)
        if (received + failed + excluded > row['listed']
                or (total is not None and (type(total) is not int or total < row['listed']))
                or remaining != (None if total is None else total - received - failed - excluded)
                or row['halted'] is not halted or row['complete'] is not (remaining == failed == 0 and not halted)):
            raise ValueError('EXTRA_RELEASE_COUNTS_INVALID')
        if halted or not received:
            if {'file', 'count', 'sha256'} & row.keys():
                raise ValueError('EXTRA_RELEASE_BLOCKED_TARGET')
            continue
        name = f'{target}.zip'
        path = dest / name
        if (row['file'] != name or row['count'] != row['received']
                or path.is_symlink() or sha256(path) != row['sha256']):
            raise ValueError('EXTRA_RELEASE_CHECKSUM_INVALID')
        expected.add(name)
    if {path.name for path in dest.iterdir()} != expected:
        raise ValueError('EXTRA_RELEASE_INVENTORY')


def run_collection(out, seconds):
    credential = os.environ.get('LAW_OC', '')
    if not credential:
        raise ValueError('LAW_OC_NOT_AVAILABLE')
    daily = collector_daily_calls(out, 'extra', extra_daily_ceiling, 'EXTRA_DAILY_CALLS')
    try:
        reason = collect(Client(credential, seconds=seconds, daily=daily), out)
        summary = os.environ.get('GITHUB_STEP_SUMMARY')
        if summary:
            with open(summary, 'a', encoding='utf-8') as stream:
                stream.write(f'\n수집 종료 · {reason}\n')
    finally:
        finish_daily_calls(daily)


def report(out):
    with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as stream:
        for target, row in summaries(out).items():
            total = '확인 전' if row['total'] is None else row['total']
            remaining = '확인 전' if row['remaining'] is None else row['remaining']
            stream.write(f"\n- {target} · 목록 {row['listed']}/{total} · 받은 {row['received']} · "
                         f"남은 {remaining} · 실패 {row['failed']} · 개인정보 제외 {row['excluded']}")
            if row['halted']:
                stream.write(' · 개인정보 관문 5% 초과로 게시 중단')
            stream.write('\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('collect', 'report', 'package', 'mark-published'))
    parser.add_argument('--out', type=Path, default=Path('auto/extra-collection'))
    parser.add_argument('--dest', type=Path, default=Path('release-extra'))
    parser.add_argument('--scan-dir', type=Path, default=Path('auto/extra-release-scan'))
    parser.add_argument('--seconds', type=int, default=3500)
    args = parser.parse_args()
    try:
        if args.action == 'collect':
            run_collection(args.out, args.seconds)
        elif args.action == 'report':
            report(args.out)
        elif args.action == 'package':
            manifest = package(args.out, args.dest, args.scan_dir)
            if manifest:
                write_outputs(ready='true', complete=str(manifest['complete']).lower())
        else:
            save(args.out / 'published.json', summaries(args.out))
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, zipfile.BadZipFile):
        message = 'EXTRA_' + args.action.upper().replace('-', '_') + '_FAILED'
        summary = os.environ.get('GITHUB_STEP_SUMMARY')
        if summary and args.action != 'report':
            with open(summary, 'a', encoding='utf-8') as stream:
                stream.write(f'\n- {message}\n')
        print(message)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
