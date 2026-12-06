#!/usr/bin/env python3
"""Collect, package and report the extra DRF catalogs."""
import argparse
from json import JSONDecodeError, dumps
from datetime import datetime
import hashlib
import os
from pathlib import Path
from shutil import copyfileobj
from subprocess import SubprocessError
import sys
import zipfile

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1] / 'src')]

from bblove_committee_release import EXCLUSION_HALT_PERCENT, record_bytes
from bblove_extra_collect import (COLLECTION_SECONDS, SCHEMAS, TARGETS,
                                 ExtraClient, collect, extra_daily_ceiling, open_checkpoint)
from bblove_law_all import (collector_daily_calls, finish_daily_calls, now,
                            save, stamp, write_outputs)
from bblove_storage import strict_json
from bblove_treaty_collect import RUN_ERRORS
from extra_release_resume import download_and_restore, write_resume_bundle


# Accept only fixed codes emitted by the collector and its checkpoint, transport and ledger.
# Exception messages from parsers, the filesystem or subprocesses can contain source data.
COLLECT_ERROR_CODES = frozenset({
    'LAW_OC_NOT_AVAILABLE', 'EXTRA_DAILY_CALLS_INVALID', 'EXTRA_CALL_COUNT_MISMATCH',
    'DAILY_CALL_LEDGER_INVALID', 'DAILY_CALL_LEDGER_IO_FAILED',
    'DAILY_CALL_REMOTE_LEDGER_REQUIRED', 'DAILY_CALL_REMOTE_LEDGER_INVALID',
    'DAILY_CALL_REMOTE_LEDGER_FAILED', 'LAW_ALL_DAILY_CALLS_INVALID',
    'EXTRA_SERIAL_INVALID', 'EXTRA_TOTAL_INVALID', 'EXTRA_DATE_INVALID',
    'EXTRA_OBJECT_MISSING', 'EXTRA_LIST_ROWS_INVALID', 'EXTRA_LIST_ROW_INVALID',
    'EXTRA_CATALOG_TOTAL_MISMATCH', 'EXTRA_CHECKPOINT_INVALID',
    'EXTRA_CHECKPOINT_OUTCOMES_INVALID', 'EXTRA_CHECKPOINT_RAW_INVALID',
    'EXTRA_CHECKPOINT_PRIVACY', 'RESUME_SOURCE_INVALID', 'REQUEST_FAILED_AFTER_RETRIES',
    'TREATY_CHECKPOINT_RESTART_INVALID', 'TREATY_CHECKPOINT_TOTAL_INVALID',
    'TREATY_CHECKPOINT_ROW_INVALID', 'TREATY_CHECKPOINT_REFRESH_INVALID',
    'TREATY_CHECKPOINT_LIST_INVALID', 'TREATY_CHECKPOINT_RETRY_INVALID',
    'TREATY_CHECKPOINT_OUTCOME_INVALID', 'TREATY_CHECKPOINT_RAW_INVALID',
    'TREATY_CHECKPOINT_PRIVACY',
})

COLLECT_ERROR_TYPES = (
    (JSONDecodeError, 'JSON_INVALID'),
    (UnicodeError, 'ENCODING_INVALID'),
    (RecursionError, 'NESTING_LIMIT'),
    (OSError, 'IO_ERROR'),
    (SubprocessError, 'SUBPROCESS_ERROR'),
    (LookupError, 'LOOKUP_ERROR'),
    (TypeError, 'TYPE_ERROR'),
    (AttributeError, 'ATTRIBUTE_ERROR'),
    (ValueError, 'INVALID_VALUE'),
)


def collect_failure_reason(exc):
    if len(exc.args) == 1 and type(exc.args[0]) is str and exc.args[0] in COLLECT_ERROR_CODES:
        return exc.args[0]
    return next((code for kind, code in COLLECT_ERROR_TYPES if isinstance(exc, kind)),
                'UNEXPECTED_ERROR')


def summaries(out):
    rows = {}
    for target in TARGETS:
        row = open_checkpoint(out, target).counts()
        usable = row['received'] + row['excluded']
        halted = 100 * row['excluded'] > EXCLUSION_HALT_PERCENT * usable
        rows[target] = dict(row, halted=halted, complete=is_complete(row, halted))
    return rows


def is_complete(row, halted):
    return (row['remaining'] == row['failed'] == 0 and not halted and not row.get('search_progress')
            and not row.get('pending_catalog_day') and not row.get('error')
            and not any(counts['FAILED'] for counts in row.get('language_status', {}).values()))


def sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def bundle_records(checkpoint):
    if checkpoint.out.name == 'trty':
        for sid, languages, normalized in checkpoint.release_records():
            yield {f'raw/{sid}/{lang}.json': raw for lang, raw in languages.items()}, normalized
        return
    for sid in checkpoint.ids:
        if checkpoint.raw_path(sid).is_file():
            raw, normalized = checkpoint.read(sid)
            yield {f'raw/{sid}.json': raw}, normalized


def write_bundle(checkpoint, path, scan_path):
    # Keep the normalized stream available for the credential scan before uploading the ZIP.
    count = 0
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as bundle, scan_path.open('w+b') as records:
        for originals, normalized in bundle_records(checkpoint):
            for name, raw in originals.items():
                bundle.writestr(name, raw)
            records.write(record_bytes(normalized) + b'\n')
            count += 1
        records.seek(0)
        with bundle.open('records.jsonl', 'w', force_zip64=True) as dest:
            copyfileobj(records, dest)
    return count


def package(out, dest, scan_dir):
    rows = summaries(out)
    published = out / 'published.json'
    if published.exists() and strict_json(published.read_bytes()) == rows:
        return
    available = [target for target, row in rows.items() if row['received'] and not row['halted']]
    complete = all(row['complete'] for row in rows.values())
    checkpoints = {target: open_checkpoint(out, target) for target, row in rows.items() if not row['halted']}
    if (not any(cp.catalog_path.exists() or (cp.out / 'raw').is_dir() for cp in checkpoints.values())
            and not any(row['halted'] or row.get('error') for row in rows.values())):
        return
    scan_dir.mkdir(parents=True, exist_ok=False)
    dest.mkdir(parents=True, exist_ok=False)
    manifest = {'kind': 'extra-raw', 'format_version': 1, 'collected_at': stamp(),
                'complete': complete, 'targets': rows}
    for target in available:
        path = dest / f'{target}.zip'
        count = write_bundle(checkpoints[target], path, scan_dir / f'{target}.jsonl')
        if count != rows[target]['received'] or path.stat().st_size >= 2 * 1024**3:
            raise ValueError('EXTRA_RELEASE_BUNDLE_INVALID')
        rows[target] = dict(rows[target], file=path.name, count=count, sha256=sha256(path))
    resume = dest / 'resume.zip'
    targets = write_resume_bundle(checkpoints, resume)
    if resume.stat().st_size >= 2 * 1024**3:
        raise ValueError('EXTRA_RELEASE_BUNDLE_INVALID')
    manifest['resume'] = {'file': resume.name, 'sha256': sha256(resume), 'targets': targets}
    save(dest / 'manifest.json', manifest)
    verify(dest)
    return manifest


def verify(dest):
    manifest = strict_json((dest / 'manifest.json').read_bytes())
    if (manifest['kind'] != 'extra-raw' or manifest['format_version'] != 1
            or set(manifest['targets']) not in (set(SCHEMAS), set(TARGETS))
            or ('resume' in manifest) != ('trty' in manifest['targets'])
            or datetime.fromisoformat(manifest['collected_at']).tzinfo is None
            or manifest['complete'] is not all(row['complete'] for row in manifest['targets'].values())):
        raise ValueError('EXTRA_RELEASE_MANIFEST_INVALID')
    expected = {'manifest.json'}
    for target, row in manifest['targets'].items():
        if 'error' in row and (target != 'trty' or not isinstance(row['error'], str)
                               or row['error'] not in RUN_ERRORS):
            raise ValueError('EXTRA_RELEASE_TARGET_ERROR_INVALID')
        if any(type(row[key]) is not int or row[key] < 0 for key in ('listed', 'received', 'failed', 'excluded')):
            raise ValueError('EXTRA_RELEASE_COUNTS_INVALID')
        received, failed, excluded = (row[key] for key in ('received', 'failed', 'excluded'))
        total, remaining = row['total'], row['remaining']
        halted = 100 * excluded > EXCLUSION_HALT_PERCENT * (received + excluded)
        if (received + failed + excluded > row['listed']
                or (total is not None and (type(total) is not int or total < row['listed']))
                or remaining != (None if total is None else total - received - failed - excluded)
                or row['halted'] is not halted or row['complete'] is not is_complete(row, halted)):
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
    if 'resume' in manifest:
        resume = manifest['resume']
        name = 'resume.zip'
        path = dest / name
        targets = resume['targets']
        if (resume['file'] != name or not isinstance(targets, list) or len(set(targets)) != len(targets)
                or not set(targets) <= {t for t, row in manifest['targets'].items() if not row['halted']}
                or any(t not in targets and not row['halted'] and
                       (row['total'] is not None or row.get('search_progress') or row.get('error'))
                       for t, row in manifest['targets'].items())
                or path.is_symlink() or sha256(path) != resume['sha256']):
            raise ValueError('EXTRA_RELEASE_CHECKSUM_INVALID')
        expected.add(name)
    if {path.name for path in dest.iterdir()} != expected:
        raise ValueError('EXTRA_RELEASE_INVENTORY')
    return manifest


def next_work_day(out, day):
    for target in SCHEMAS:
        checkpoint = open_checkpoint(out, target)
        # The manifest still counts skipped serials as missing documents, but they cannot be requested.
        if not checkpoint.listed or checkpoint.counts()['remaining'] > checkpoint.stats['list_serial_invalid']:
            return day
    return open_checkpoint(out, 'trty').next_work_day(day)


def run_collection(out, seconds, attempts):
    credential = os.environ.get('LAW_OC', '')
    if not credential:
        raise ValueError('LAW_OC_NOT_AVAILABLE')
    daily = collector_daily_calls(out, 'extra', extra_daily_ceiling, 'EXTRA_DAILY_CALLS')
    try:
        client = ExtraClient(credential, seconds=seconds, daily=daily)
        reason = collect(client, out, attempts=attempts)
        counted = sum(sum(counts.values()) for counts in attempts.values())
        if counted != client.calls:
            raise ValueError('EXTRA_CALL_COUNT_MISMATCH')
        summary = os.environ.get('GITHUB_STEP_SUMMARY')
        if summary:
            with open(summary, 'a', encoding='utf-8') as stream:
                stream.write(f'\n수집 종료 · {reason} · 이번 실행 API 호출 {counted}회\n')
                for target, counts in attempts.items():
                    stream.write(f"- {target} · 목록 호출 {counts['list']}회 · 상세 호출 {counts['detail']}회\n")
    finally:
        finish_daily_calls(daily)


def report(out):
    rows = summaries(out)
    shapes = {target: rows[target]['list_date_shapes'] for target in SCHEMAS}
    print('EXTRA_LIST_DATE_SHAPES ' + dumps(shapes, ensure_ascii=False, sort_keys=True))
    with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as stream:
        for target, row in rows.items():
            if error := row.get('error'):
                stream.write(f'\n- trty 실패 · {error}\n')
            total = '확인 전' if row['total'] is None else row['total']
            remaining = '확인 전' if row['remaining'] is None else row['remaining']
            stream.write(f"\n- {target} · 목록 {row['listed']}/{total} · 받은 {row['received']} · "
                         f"남은 {remaining} · 실패 {row['failed']} · 개인정보 제외 {row['excluded']}")
            if row['halted']:
                stream.write(' · 개인정보 관문 5% 초과로 게시 중단')
            stream.write('\n')
            if target != 'trty':
                stream.write(f"  - 목록 날짜 오류 {row['list_date_invalid']} · 제목/번호 오류 "
                             f"{row['list_row_invalid']} · 일련번호 오류 {row['list_serial_invalid']} · "
                             f"받은 문서 날짜 없음 {row['detail_date_missing']}\n")
                continue
            for query in row['search_totals']:
                stream.write(f"  - 제목 검색 {query} · totalCnt {row['search_totals'][query]}\n")
            for query, entry in row['search_progress'].items():
                stream.write(f"  - 진행 중인 제목 검색 {query} · 목록 {entry['listed']}/{entry['total']}\n")
            stream.write(f"  - 일련번호 합집합 {row['listed']} · 영문 없음 {row['english_missing']} · "
                         f"한글 본문 없음 {row['korean_body_missing']}\n")
            for lang, counts in row['language_status'].items():
                stream.write(f"  - {lang} · 성공 {counts['SUCCESS']} · 실패 {counts['FAILED']} · "
                             f"개인정보 제외 {counts['EXCLUDED']} · 남은 {counts['PENDING']}\n")
            for key, count in sorted(row['unexpected_roots'].items()):
                stream.write(f"  - 다른 최상위 키 `{key}` · {count}\n")
            for rule, count in sorted(row['privacy_rules'].items()):
                stream.write(f"  - 개인정보 규칙 {rule} · {count}\n")
            for label, bucket in row['korean_body_lengths'].items():
                stream.write(f"  - 한글 본문 {label}자 · {bucket['count']}건 · "
                             f"첨부파일 있음 {bucket['with_attachments']}건\n")


def report_resume(sources):
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a', encoding='utf-8') as stream:
            for target, source in sources.items():
                stream.write(f'\n- {target} · 이어 받은 곳: {source}\n')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('resume', 'collect', 'report', 'package', 'mark-published', 'check-work'))
    parser.add_argument('--out', type=Path, default=Path('auto/extra-collection'))
    parser.add_argument('--dest', type=Path, default=Path('release-extra'))
    parser.add_argument('--scan-dir', type=Path, default=Path('auto/extra-release-scan'))
    parser.add_argument('--seconds', type=int, default=COLLECTION_SECONDS)
    args = parser.parse_args(argv)
    attempts = {}
    try:
        if args.action == 'resume':
            report_resume(download_and_restore(args.out, verify, summaries))
        elif args.action == 'check-work':
            day = now().date()
            if next_work_day(args.out, day) > day:
                write_outputs(skip='true')
                with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as stream:
                    stream.write('요청 가능한 남은 문서 0 · 오늘 예정된 목록 갱신·영문 재시도 없음\n')
        elif args.action == 'collect':
            run_collection(args.out, args.seconds, attempts)
        elif args.action == 'report':
            report(args.out)
        elif args.action == 'package':
            manifest = package(args.out, args.dest, args.scan_dir)
            if manifest:
                write_outputs(ready='true', complete=str(manifest['complete']).lower())
        else:
            save(args.out / 'published.json', summaries(args.out))
    except (OSError, ValueError, RuntimeError, LookupError, TypeError, AttributeError,
            SubprocessError, zipfile.BadZipFile) as exc:
        message = ('RESUME_SOURCE_INVALID' if args.action == 'resume' else
                   'EXTRA_' + args.action.upper().replace('-', '_') + '_FAILED')
        if args.action == 'collect':
            # Fixed order: trty list/detail, expc list/detail, detc list/detail.
            counts = [attempts.get(target, {}).get(kind, 0)
                      for target in TARGETS for kind in ('list', 'detail')]
            message += ':' + collect_failure_reason(exc) + ' ' + ' '.join(map(str, counts))
            print(message, flush=True)
        summary = os.environ.get('GITHUB_STEP_SUMMARY')
        if summary and args.action != 'report':
            try:
                with open(summary, 'a', encoding='utf-8') as stream:
                    stream.write(f'\n- {message}\n')
            except OSError:
                if args.action != 'collect':
                    raise
        if args.action != 'collect':
            print(message)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
