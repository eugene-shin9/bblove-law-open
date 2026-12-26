#!/usr/bin/env python3
"""Collect, package and report the extra DRF catalogs."""
import argparse
from collections import Counter
from json import dumps
from datetime import datetime, timedelta
import hashlib
import os
import re
from pathlib import Path
from shutil import copyfileobj
from subprocess import SubprocessError
import sys
import zipfile

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1] / 'src')]

from bblove_committee_release import EXCLUSION_HALT_PERCENT, record_bytes
from bblove_extra_collect import (COLLECTION_SECONDS, RETRYABLE_DETAIL_CODES, SCHEMAS, TARGETS,
                                 ExtraClient, collect, collection_day, extra_daily_ceiling,
                                 open_checkpoint, safe_number, review_queue)
from bblove_law_all import (collector_daily_calls, finish_daily_calls,
                            save, stamp, write_outputs)
from bblove_storage import strict_json
from bblove_treaty_collect import DETAIL_REASONS, RUN_ERRORS
from extra_release_resume import (NoValidRelease, collect_failure_reason, download_and_restore,
                                  write_resume_bundle)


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


def publication_counts(rows):
    return {target: {k: v for k, v in row.items()
                     if k not in ('catalog_checked', 'catalog_observed_total', 'catalog_new_ids')}
            for target, row in rows.items()}


def package(out, dest, scan_dir):
    rows = summaries(out)
    published = out / 'published.json'
    if (published.exists() and not (out / 'unpublished.json').exists()
            and publication_counts(strict_json(published.read_bytes())) == publication_counts(rows)):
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


def verify_unreceived(target, row):
    if not {'unreceived', 'unreceived_blank'} & row.keys():
        return
    entries = row.get('unreceived')
    blank = row.get('unreceived_blank')
    invalid = 'EXTRA_RELEASE_UNRECEIVED_INVALID'
    if (target not in SCHEMAS or not isinstance(entries, list) or type(blank) is not int
            or len(entries) != row['failed'] + row['excluded']):
        raise ValueError(invalid)
    seen, previous = set(), -1
    for item in entries:
        if (not isinstance(item, dict) or item.keys() != {'id', 'case_no', 'reason', 'status'}
                or not all(isinstance(v, str) for v in item.values())
                or not re.fullmatch(r'[0-9]{1,12}', item['id'])
                or item['id'] in seen or int(item['id']) < previous
                or item['status'] not in ('FAILED', 'EXCLUDED')
                or not re.fullmatch(r'[A-Z0-9_]{0,80}', item['reason'])
                or safe_number(item['case_no']) != item['case_no']):
            raise ValueError(invalid)
        seen.add(item['id'])
        previous = int(item['id'])
    if (sum(e['status'] == 'FAILED' for e in entries) != row['failed']
            or sum(not e['case_no'] for e in entries) != blank):
        raise ValueError(invalid)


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
        verify_unreceived(target, row)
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
    due = open_checkpoint(out, 'trty').next_work_day(day)
    checkpoints = [open_checkpoint(out, t) for t in SCHEMAS]
    empty_count = sum(d == day.isoformat() for cp in checkpoints for d in cp.empty_attempts.values())
    for checkpoint in checkpoints:
        if checkpoint.pending_review or checkpoint.backfill or any(
                empty_count < 50 or checkpoint.failed_reasons[sid] != 'EXTRA_DETAIL_FIELDS_EMPTY'
                for sid in checkpoint.due(day)):
            return day
        if not checkpoint.listed or checkpoint.refresh['catalog_checked'] != day.isoformat():
            return day
        # Invalid serials count as missing documents but cannot be requested.
        requestable = checkpoint.counts()['remaining'] - checkpoint.stats['list_serial_invalid']
        if requestable > 0:
            counted_today = sum(entry['day'] == day.isoformat() for entry in checkpoint.retries.values())
            if counted_today != requestable:
                return day
            due = min(due, day + timedelta(days=1))
    if review_queue({cp.target: cp for cp in checkpoints}, day, schedule=True):
        return day
    return min(due, day + timedelta(days=1))


def run_collection(out, seconds, attempts):
    daily = None
    stopped = set()
    results = Counter()
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    try:
        try:
            credential = os.environ.get('LAW_OC', '')
            if not credential:
                raise ValueError('LAW_OC_NOT_AVAILABLE')
            daily = collector_daily_calls(out, 'extra', extra_daily_ceiling, 'EXTRA_DAILY_CALLS')
            client = ExtraClient(credential, seconds=seconds, daily=daily)
            reason = collect(client, out, collection_day(), attempts=attempts, stopped=stopped,
                             results=results)
        finally:
            common = ('blank_body', 'blank_title_or_number', 'other_failed', 'request_failed', 'excluded')
            names = {'detc': ('fulltext', 'summary_only', 'holding_only', *common, 'short'),
                     'expc': ('received', *common)}
            shapes = {t: {key: results[t, key] for key in keys} for t, keys in names.items()}
            print('EXTRA_RECHECK_SHAPES ' + dumps(shapes))
            if summary:
                counts = Counter(shapes['detc']) + Counter(shapes['expc'])
                partial = counts['summary_only'] + counts['holding_only']
                received = counts['fulltext'] + partial + counts['received']
                total = received + sum(counts[key] for key in common)
                with open(summary, 'a', encoding='utf-8') as stream:
                    stream.write(f"\n다시 확인 {total}건 → 받음 {received}(그중 헌재 전문 없음 {partial}) / "
                                 f"내용 전혀 없음 {counts['blank_body']} / 제목·사건번호 빔 {counts['blank_title_or_number']} / "
                                 f"요청 실패 {counts['request_failed']} / 그 밖 실패 {counts['other_failed']} / "
                                 f"개인정보 제외 {counts['excluded']}\n")
                    for target in SCHEMAS:
                        if target in stopped:
                            stream.write(f'\n- {target} · 연속 실패로 멈춤\n')
        counted = sum(sum(counts.values()) for counts in attempts.values())
        if counted != client.calls:
            raise ValueError('EXTRA_CALL_COUNT_MISMATCH')
        if summary:
            with open(summary, 'a', encoding='utf-8') as stream:
                stream.write(f'\n수집 종료 · {reason} · 이번 실행 API 호출 {counted}회\n')
                for target, counts in attempts.items():
                    stream.write(f"- {target} · 목록 호출 {counts['list']}회 · 상세 호출 {counts['detail']}회\n")
    finally:
        if daily is not None:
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
            breakdown = ''
            if target in SCHEMAS and row['failed']:
                reasons = row['failed_reasons']
                empty = reasons.get('EXTRA_DETAIL_FIELDS_EMPTY', 0)
                requests = sum(reasons.get(code, 0) for code in RETRYABLE_DETAIL_CODES)
                other = row['failed'] - empty - requests
                breakdown = f'(빈 칸 {empty} · 요청 실패 {requests} · 그 밖 {other})'
            remaining = '확인 전' if row['remaining'] is None else row['remaining']
            stream.write(f"\n- {target} · 목록 {row['listed']}/{total} · 받은 {row['received']} · "
                         f"남은 {remaining} · 실패 {row['failed']}{breakdown} · 개인정보 제외 {row['excluded']}")
            if row['halted']:
                stream.write(' · 개인정보 관문 5% 초과로 게시 중단')
            stream.write('\n')
            if target != 'trty':
                reasons = ' · '.join(f'{code} {count}' for code, count in row['failed_reasons'].items())
                stream.write(f"  - 다시 받을 문서 {row['retry_pending']} · 실패 사유 {reasons or '없음'}\n")
                stream.write(f"  - 목록 날짜 오류 {row['list_date_invalid']} · 제목/번호 오류 "
                             f"{row['list_row_invalid']} · 일련번호 오류 {row['list_serial_invalid']} · "
                             f"받은 문서 날짜 없음 {row['detail_date_missing']}\n")
                continue
            for query in row['search_totals']:
                stream.write(f"  - 제목 검색 {query} · totalCnt {row['search_totals'][query]}\n")
            stream.write("  - treaty_query_filtered=" + dumps(row['treaty_query_filtered'], ensure_ascii=False) + "\n")
            for query, entry in row['search_progress'].items():
                stream.write(f"  - 진행 중인 제목 검색 {query} · 목록 {entry['listed']}/{entry['total']}\n")
            stream.write(f"  - 일련번호 합집합 {row['listed']} · 영문 없음 {row['english_missing']} · "
                         f"한글 본문 없음 {row['korean_body_missing']}\n")
            for lang, counts in row['language_status'].items():
                stream.write(f"  - {lang} · 성공 {counts['SUCCESS']} · 실패 {counts['FAILED']} · "
                             f"개인정보 제외 {counts['EXCLUDED']} · 남은 {counts['PENDING']}\n")
            cp = open_checkpoint(out, 'trty')
            failed = Counter(result.get('reason') for sid in cp.ids
                             if (result := cp.outcomes(sid).get('ko', {})).get('status') == 'FAILED')
            for reason, count in sorted((reason if reason in DETAIL_REASONS else 'UNKNOWN', count)
                                        for reason, count in failed.items()):
                stream.write(f'  - TREATY_KO_FAILED {reason} {count}\n')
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
            day = collection_day()
            if next_work_day(args.out, day) > day:
                write_outputs(skip='true')
                with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as stream:
                    stream.write('오늘 요청할 문서 0 · 오늘 예정된 목록 갱신·재시도 없음\n')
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
            (args.out / 'unpublished.json').unlink(missing_ok=True)
    except (OSError, ValueError, RuntimeError, LookupError, TypeError, AttributeError,
            SubprocessError, zipfile.BadZipFile) as exc:
        message = ('RESUME_SOURCE_INVALID' if args.action == 'resume' else
                   'EXTRA_' + args.action.upper().replace('-', '_') + '_FAILED')
        if isinstance(exc, NoValidRelease):
            message = 'RESUME_NO_VALID_RELEASE'
        elif args.action == 'collect':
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
