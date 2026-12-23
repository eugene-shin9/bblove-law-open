#!/usr/bin/env python3
"""Decide whether a serialized collector wake has work, without contacting DRF."""
import argparse
from datetime import date, datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from bblove_admrul import admrul_daily_ceiling
from bblove_extra_collect import extra_daily_ceiling
from bblove_law_all import (COLLECTION_WEEKDAYS, DailyLedgerError, GitHubDailyCalls, KST,
                            law_daily_ceiling, now, save, write_outputs)
from bblove_precedent_collect import precedent_daily_ceiling
from bblove_storage import strict_json

WEEKLY = {'law', 'admrul', 'mofe'}
CEILINGS = {'law': law_daily_ceiling, 'admrul': admrul_daily_ceiling,
            'prec': precedent_daily_ceiling, 'extra': extra_daily_ceiling}
SETTINGS = {'law': 'LAW_ALL_DAILY_CALLS', 'admrul': 'ADMRUL_DAILY_CALLS',
            'prec': 'PRECEDENT_DAILY_CALLS', 'extra': 'EXTRA_DAILY_CALLS'}
RECEIPT = Path('auto/schedule-state.json')
DONE = ('COMPLETE', 'PASS_DONE')
PREC_CACHE_KEYS = {'summary': r'precedent-summary-v2-[0-9]+-[0-9]+',
                   'fulltext': r'fulltext-v2-[0-9]+-[0-9]+'}


def same_week(day, other):
    return day.isocalendar()[:2] == other.isocalendar()[:2]


def published_this_week(collector, day):
    result = subprocess.run(
        ['gh', 'release', 'list', '--exclude-drafts', '--exclude-pre-releases', '--limit', '100',
         '--json', 'tagName,publishedAt', '--repo', os.environ['GITHUB_REPOSITORY']],
        capture_output=True, check=True, text=True, timeout=15)
    pattern = re.compile(rf'{collector}-[0-9]{{8}}-[0-9]+')
    return any(pattern.fullmatch(row['tagName']) and row['publishedAt'] and
               same_week(day, datetime.fromisoformat(row['publishedAt']).astimezone(KST).date())
               for row in json.loads(result.stdout))


def ledger_status(collector, day):
    ceiling = CEILINGS[collector]
    setting = os.environ.get(SETTINGS[collector])
    limit = ceiling(day)
    if setting is not None:
        if not re.fullmatch(r'[0-9]{1,4}', setting) or int(setting) < 1 or (
                collector == 'law' and int(setting) > limit):
            raise ValueError('SCHEDULE_CALL_LIMIT_INVALID')
        limit = min(limit, int(setting))
    tag = GitHubDailyCalls.TAG if collector == 'law' else f'{GitHubDailyCalls.TAG}-{collector}'
    ledger = GitHubDailyCalls(os.environ['GITHUB_REPOSITORY'], os.environ['GITHUB_SHA'],
                             os.environ['GH_TOKEN'], tag=tag, ceiling=ceiling)
    _, calls, reserved, recorded_day = ledger.lookup_state(day)
    return calls >= limit, reserved, recorded_day


def skip_reason(collector, day, *, receipt=None, force=False,
                released=published_this_week, ledger=ledger_status):
    if day.weekday() not in COLLECTION_WEEKDAYS[collector]:
        return '허용 KST 요일 밖'
    receipt = receipt or {}
    if not force:
        if collector == 'prec' and receipt.get('complete_on') == day.isoformat():
            return '오늘 요지·위원회·전문 수집 완료'
        if (collector == 'extra' and receipt.get('sha') and receipt['sha'] == os.environ.get('GITHUB_SHA')
                and day < date.fromisoformat(receipt.get('next_work_day', day.isoformat()))):
            return '오늘 요청할 문서 0 · 오늘 예정된 목록 갱신·재시도 없음'
        if collector in WEEKLY and released(collector, day):
            return '이번 KST 주에 게시된 수집본 있음'
    if collector in CEILINGS:
        capped, reserved, recorded_day = ledger(collector, day)
        if collector == 'law' and day.weekday() != 0:
            started = date.fromisoformat(receipt['started_on']) if 'started_on' in receipt else None
            if not any(other and same_week(day, other) for other in (started, recorded_day)):
                return '이번 KST 주에 이어받을 법령 수집 없음'
        if reserved:
            return '미정산(중단된 실행) · 오늘 예약분 유지'
        if capped and collector != 'law':
            return '오늘 호출 상한 모두 사용'
        if capped:
            # A settled law run may still have a finished cache awaiting publication.
            return '오늘 호출 상한 모두 사용' if not receipt.get('publish_on_cap') else None
    return None


def weekly_checkpoint_complete(collector, day):
    path = Path('auto') / collector / 'manifest.json'
    if not path.is_file():
        return False
    manifest = strict_json(path.read_bytes())
    return (manifest.get('status') == 'COMPLETE' and
            same_week(day, date.fromisoformat(manifest['date'])))


def read_receipt():
    try:
        receipt = strict_json(RECEIPT.read_bytes())
        if not isinstance(receipt, dict):
            raise ValueError('COLLECTION_SCHEDULE_RECEIPT_IGNORED')
        for key in ('next_work_day', 'started_on', 'complete_on'):
            if key in receipt:
                value = receipt[key]
                if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
                    raise ValueError('COLLECTION_SCHEDULE_RECEIPT_IGNORED')
        if 'publish_on_cap' in receipt and type(receipt['publish_on_cap']) is not bool:
            raise ValueError('COLLECTION_SCHEDULE_RECEIPT_IGNORED')
        return receipt
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError):
        message = 'COLLECTION_SCHEDULE_RECEIPT_IGNORED'
        print(message)
        if summary := os.environ.get('GITHUB_STEP_SUMMARY'):
            with open(summary, 'a', encoding='utf-8') as stream:
                stream.write(f'\n- {message}\n')
        return {}


def precedent_progress(day):
    receipt = read_receipt()
    if receipt.get('progress_on') != day.isoformat() or os.environ.get('FORCE') == 'true':
        return {}
    progress = {}
    for component, pattern in PREC_CACHE_KEYS.items():
        key = os.environ.get(f'{component.upper()}_RESTORED_KEY', '')
        if re.fullmatch(pattern, key) and key == receipt.get(f'{component}_cache_key'):
            progress[f'{component}_cache_key'] = key
    if progress.get('summary_cache_key') and receipt.get('summary_outcome') in DONE:
        progress['summary_outcome'] = receipt['summary_outcome']
    else:
        return {}  # Fulltext completion is tied to the summary inventory it processed.
    return progress


def committee_stale(path, day):
    if not path.is_file():
        return False
    m = strict_json(path.read_bytes())
    docs = m['documents']
    if not m.get('incremental') and (not m['catalogs'].get('decc', {}).get('complete')
                                     or any(d['status'] == 'PENDING' for d in docs)):
        received = sum(d['status'] == 'SUCCESS' for d in docs)
        total = m['catalogs'].get('decc', {}).get('total', '?')
        if summary := os.getenv('GITHUB_STEP_SUMMARY'):
            with open(summary, 'a') as stream:
                print(f'재결례 처음부터 다시 받는 중 · {received} / {total}', file=stream)
        return False
    return (day - date.fromisoformat(m['last_catalog_date'])).days > 8


def precedent_receipt(day):
    progress = precedent_progress(day)
    if os.environ.get('SUMMARY_OUTCOME') in DONE and os.environ.get('SUMMARY_PUBLISHED') == 'true':
        key = os.environ.get('SUMMARY_SAVED_KEY', '')
        if re.fullmatch(PREC_CACHE_KEYS['summary'], key):
            progress.update(summary_cache_key=key, summary_outcome=os.environ['SUMMARY_OUTCOME'])
    if os.environ.get('FULLTEXT_OUTCOME') == 'COMPLETE' and os.environ.get('FULLTEXT_FINAL') in ('PUBLISHED', 'NO_DELTA'):
        key = os.environ.get('FULLTEXT_SAVED_KEY', '')
        if re.fullmatch(PREC_CACHE_KEYS['fulltext'], key):
            progress['fulltext_cache_key'] = key
    if not progress:
        return None
    progress['progress_on'] = day.isoformat()
    if (progress.get('summary_cache_key') and progress.get('fulltext_cache_key')
            and os.environ.get('COMMITTEE_PUBLISHED') == 'true'
            and os.environ.get('SUMMARY_PUBLISHED') != 'false'
            and os.environ.get('COMMITTEE_BLOCKED') != 'true'):
        progress['complete_on'] = day.isoformat()
    return progress


def write_receipt(collector, day):
    if collector == 'law':
        root = Path('auto/official-all')
        states = [strict_json(path.read_bytes()) for name in ('manifest.json', 'attempt.json')
                  if (path := root / name).is_file()]
        starts = [(datetime.fromisoformat(state['started_at']).astimezone(KST).date(),
                   state['status']) for state in states if state.get('started_at')]
        if not starts:
            return
        value = {'started_on': max(start for start, _ in starts).isoformat(),
                 'publish_on_cap': any(status == 'COMPLETE' and same_week(day, start)
                                       for start, status in starts)}
    elif collector == 'prec':
        value = precedent_receipt(day)
        if value is None:
            return
    else:
        from collect_extra import next_work_day
        next_day = next_work_day(Path('auto/extra-collection'), day)
        if next_day <= day:
            return
        value = {'next_work_day': next_day.isoformat(), 'sha': os.environ.get('GITHUB_SHA')}
    save(RECEIPT, value)
    write_outputs(saved='true')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('check', 'record', 'check-weekly-cache', 'resume-prec'))
    parser.add_argument('collector', choices=COLLECTION_WEEKDAYS)
    args = parser.parse_args()
    try:
        if args.action == 'resume-prec':
            if args.collector != 'prec':
                parser.error('resume-prec requires the prec collector')
            progress = precedent_progress(date.fromisoformat(os.environ['COLLECT_KST_DAY']))
            write_outputs(summary=progress.get('summary_outcome', ''),
                          fulltext=str('fulltext_cache_key' in progress).lower())
            return 0
        if args.action == 'check-weekly-cache':
            day = date.fromisoformat(os.environ['COLLECT_KST_DAY'])
            if os.environ.get('FORCE') != 'true' and weekly_checkpoint_complete(args.collector, day):
                write_outputs(publish_only='true')
                with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as stream:
                    stream.write('이번 KST 주 수집 완료 · 체크포인트에서 게시 이어 받음\n')
            return 0
        if args.action == 'record':
            write_receipt(args.collector, date.fromisoformat(os.environ['COLLECT_KST_DAY']))
            return 0
        day = now().date()
        receipt = read_receipt()
        reason = skip_reason(args.collector, day, receipt=receipt, force=os.environ.get('FORCE') == 'true')
        write_outputs(run=str(reason is None).lower(), day=day.isoformat())
        if reason:
            with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as stream:
                stream.write(f'수집 건너뜀 · {day} KST · {reason}\n')
    except (DailyLedgerError, OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        print('::error::COLLECTION_SCHEDULE_STATE_UNAVAILABLE')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
