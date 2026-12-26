#!/usr/bin/env python3
"""Long-running, resumable collection of precedent / NTS interpretation / tax-tribunal summaries.

Runs bblove_precedent_collect.collect() repeatedly with a fresh Client (each Client is capped
at about 58 minutes by design) until the whole catalog pass finishes or the overall time budget
is used. The cache directory is the only state; the next run resumes from it.

Outcomes (also written as `outcome=` / `complete=` step outputs):
  COMPLETE        every listed document collected
  PASS_DONE       every document attempted; some FAILED (listed in the manifest)
  PAUSED          time budget reached; resume next run (exit 0)
  FAILED          catalog/cache failure (attempt.json); exit 1
Only summary fields are stored (no full text), as in the original collector.
"""
import argparse
from datetime import date
import json
import os
from pathlib import Path
import shutil
import re
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from bblove_law_all import (Client, DAILY_CALL_CAP, DailyLedgerError, collector_daily_calls,
                            finish_daily_calls, now, scheduled_day_changed, today)  # noqa: E402
from bblove_precedent_collect import (PERMANENT_FAILURES, collect, collect_fulltext, precedent_daily_ceiling,
                                      release_documents, reset_increment, verify_cache)  # noqa: E402

from bblove_committee_release import committee_ready  # noqa: E402

MIN_SLICE = 120  # do not start a new Client with less than two minutes left
# The live catalog can change while it is being paged (new decisions are listed first by default).
# Before any detail of that target is fetched, restarting that one catalog is safe and loses nothing.
RESETTABLE = {'CATALOG_COUNT_CHANGED', 'CATALOG_DUPLICATE_ID', 'CATALOG_INCOMPLETE'}
TARGET_ORDER = ('prec', 'ntsCgmExpc', 'ttSpecialDecc')
MAX_RESETS = 2


def outcome(out):
    path = Path(out) / 'manifest.json'
    if not path.exists():
        return 'FAILED'
    return manifest_outcome(json.loads(path.read_text(encoding='utf-8')))


def manifest_outcome(m):
    docs = m.get('documents', [])
    catalogs_done = bool(m.get('catalogs')) and all(c.get('complete') for c in m['catalogs'].values())
    if m.get('incremental') and not m['incremental'].get('complete'):
        return 'PAUSED'
    if m.get('incremental', {}).get('recovery', {}).get('complete') is False:
        return 'PAUSED'
    if m.get('stop_reason') or any(d.get('status') == 'PENDING' for d in docs) or not catalogs_done:
        return 'PAUSED'
    return 'COMPLETE' if m.get('status') == 'COMPLETE' else 'PASS_DONE'


def reset_catalog(out, targets=TARGET_ORDER):
    """Restart an unfinished listing without discarding fetched details or older rounds."""
    out = Path(out)
    path = out / 'manifest.json'
    if not path.exists():
        return None
    m = json.loads(path.read_text(encoding='utf-8'))
    catalogs = m.get('catalogs', {})
    inc = m.get('incremental')
    if inc and inc.get('complete') is False:
        target = next((t for t in targets if t in catalogs
                       and catalogs[t].get('increments')
                       and not catalogs[t]['increments'][-1].get('complete')), None)
        if target is None:
            return None
        return reset_increment(out, m, target)
    target = next((t for t in targets if t in catalogs and not catalogs[t].get('complete')), None)
    if target is None or any(d.get('target') == target and 'sha256' in d for d in m.get('documents', [])):
        return None
    for page in [p for p in m.get('pages', []) if p.get('target') == target]:
        (out / page['path']).unlink(missing_ok=True)
    m['pages'] = [p for p in m.get('pages', []) if p.get('target') != target]
    m['documents'] = [d for d in m.get('documents', []) if d.get('target') != target]
    catalogs[target] = {'next_page': 1, 'complete': False}
    m.pop('stop_reason', None)
    path.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding='utf-8')
    return target


def run(out, scope, total_seconds, client_factory, clock=time.monotonic, collect_fn=collect, date=None, min_days=1, targets=None, reconcile=False):
    out = Path(out)
    deadline = clock() + total_seconds
    stop = lambda: 'TIME_BUDGET' if clock() >= deadline else None  # noqa: E731
    date = date or today()
    attempt = out / 'attempt.json'
    resets = 0
    while True:
        remaining = deadline - clock()
        if remaining < MIN_SLICE or scheduled_day_changed(now().date()):
            return 'PAUSED'
        if attempt.exists():
            attempt.unlink()  # only this invocation's failures count
        collect_fn(client_factory(remaining), out, date, scope, stop=stop,
                   **({'incremental': True, 'min_days': min_days, 'reconcile': reconcile} if collect_fn is collect else {}),
                   **({'targets': targets} if targets is not None else {}))
        if attempt.exists():
            reason = json.loads(attempt.read_text(encoding='utf-8')).get('reason')
            if reason == 'CATALOG_TOTAL_DROPPED':
                reset_catalog(out, targets or TARGET_ORDER)
                return 'FAILED'
            if reason in RESETTABLE and resets < MAX_RESETS and reset_catalog(out, targets or TARGET_ORDER):
                resets += 1
                print(f'CATALOG_RESET {reason} ({resets}/{MAX_RESETS})')
                continue
            return 'FAILED'
        manifest_path = out / 'manifest.json'
        if not manifest_path.exists():
            return 'FAILED'
        m = json.loads(manifest_path.read_text(encoding='utf-8'))
        if m.get('stop_reason') in (DAILY_CALL_CAP, 'FULL_LISTING_DEFERRED'):
            return 'PAUSED'
        if reconcile and m.get('incremental', {}).get('reconciled'):
            return 'RECONCILED'
        state = manifest_outcome(m)
        if state != 'PAUSED':
            return state


def write_outputs(state, partial_targets=()):
    target = os.environ.get('GITHUB_OUTPUT')
    if target:
        with open(target, 'a', encoding='utf-8') as fh:
            fh.write(f'outcome={state}\ncomplete={"true" if state in ("COMPLETE", "PASS_DONE") else "false"}\n')
            fh.write(f'partial_targets={",".join(partial_targets)}\n')


def finished_targets(manifest):
    """Catalogs that are fully listed and have no PENDING document, in TARGET_ORDER."""
    catalogs = manifest.get('catalogs', {})
    pending = {d.get('target') for d in manifest.get('documents', []) if d.get('status') == 'PENDING'}
    return [t for t in TARGET_ORDER if catalogs.get(t, {}).get('complete') and t not in pending]


def export_complete(out, dest):
    """Copy the finished catalogs of an unfinished collection into dest/precedent-collection.

    Returns the exported targets ([] when nothing is finished or everything is, in which case the
    whole collection is published instead). The exported manifest keeps the cache schema, lists
    only the exported catalogs, pages and documents, and records them in `partial_targets` so a
    consumer never pages the missing catalogs itself.
    """
    out, dest = Path(out), Path(dest)
    path = out / 'manifest.json'
    if not path.exists():
        return []
    m = json.loads(path.read_text(encoding='utf-8'))
    targets = finished_targets(m)
    if not targets or len(targets) == len(TARGET_ORDER):
        return []
    keep = set(targets)
    export = dest / 'precedent-collection'
    if export.exists():
        shutil.rmtree(export)
    export.mkdir(parents=True)
    pages = [p for p in m.get('pages', []) if p.get('target') in keep]
    docs = release_documents(d for d in m.get('documents', []) if d.get('target') in keep)
    for item in pages + docs:
        if 'sha256' not in item:
            continue
        src = out / item['path']
        target_file = export / item['path']
        target_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, target_file)
    exported = dict(m)
    exported.update(
        catalogs={t: m['catalogs'][t] for t in targets}, pages=pages, documents=docs, partial_targets=targets,
        status='COMPLETE' if all(d.get('status') in ('SUCCESS', 'SKIPPED') for d in docs) else 'INCOMPLETE')
    exported.pop('stop_reason', None)
    (export / 'manifest.json').write_text(json.dumps(exported, ensure_ascii=False, indent=2), encoding='utf-8')
    try:
        verify_cache(export, exported)  # the export must pass the same checks a consumer applies
    except Exception as exc:
        shutil.rmtree(export)
        print(f'EXPORT_VERIFY_FAILED {exc}' if str(exc) in ('MANIFEST_SCHEMA_INVALID',) or str(exc).startswith('CACHE_')
              else 'EXPORT_VERIFY_FAILED')
        return []
    return targets


def transient_failures(manifest):
    counts = {}
    for entry in manifest.get('documents', []):
        if entry.get('status') == 'FAILED' and entry.get('reason') not in PERMANENT_FAILURES:
            reason = entry.get('reason', 'UNKNOWN_FAILURE')
            counts[reason] = counts.get(reason, 0) + 1
    return counts


def refresh_counts(manifest):
    report = manifest.get('reconciliation', {})
    day = manifest.get('date')

    def count(key):
        item = report.get(key, {})
        return item.get('count', 0) if item.get('date') == day else 0

    requested = sum(change.get('date') == day for change in report.get('changed', []))
    return requested, count('row_only'), count('skipped_updated') + count('unsupported')


def summary(out):
    path = Path(out) / 'manifest.json'
    if not path.exists():
        return {}
    m = json.loads(path.read_text(encoding='utf-8'))
    listings = sum(d.get('kind') == 'listing' and d.get('status') == 'SUCCESS' for d in m['documents'])
    pending = sum('refresh_row' in d for d in m['documents'])
    if dest := os.getenv('GITHUB_STEP_SUMMARY'):
        requested, rows, skipped = refresh_counts(m)
        with open(dest, 'a') as stream:
            print(f'요청 갱신 {requested}건 · 목록 줄 변경 {rows}건 · 미수집 출처 {skipped}건 · 갱신 대기 {pending}건', file=stream)
            print(f'목록 줄만 저장한 문서 {listings}건', file=stream)
    counts, failures = {}, {}
    for d in m.get('documents', []):
        key = f"{d.get('target')}:{d.get('status')}"
        counts[key] = counts.get(key, 0) + 1
        if d.get('status') == 'FAILED':
            # Reasons are fixed allowlisted codes (never exception text), safe to publish.
            reason = f"{d.get('target')}:{d.get('reason')}"
            failures[reason] = failures.get(reason, 0) + 1
    return {'date': m.get('date'), 'status': m.get('status'), 'stop_reason': m.get('stop_reason'),
            **({'partial_targets': m['partial_targets']} if m.get('partial_targets') else {}),
            'catalogs': {t: {k: c.get(k) for k in ('total', 'complete')} for t, c in m.get('catalogs', {}).items()},
            **({'incremental': m['incremental']} if m.get('incremental') else {}),
            'completeness': m.get('completeness', 'incremental'),
            'reconciliation': m.get('reconciliation'),
            'refresh_pending': pending,
            'counts': counts, 'failure_reasons': failures, 'transient_failures': transient_failures(m)}


RELEASE_HISTORY_LIMIT = 1000


def published_targets(release_rows):
    """Union of every published precedent release's coverage, including full releases."""
    if not isinstance(release_rows, list):
        raise ValueError('RELEASE_HISTORY_INVALID')
    targets = set()
    for row in release_rows:
        if (not isinstance(row, dict) or not isinstance(row.get('tagName'), str)
                or type(row.get('isDraft')) is not bool):
            raise ValueError('RELEASE_HISTORY_INVALID')
        if row['isDraft']:
            continue
        tag = row['tagName']
        if re.fullmatch(r'prec-[0-9]{8}', tag):
            targets.update(TARGET_ORDER)
        elif tag.startswith('prec-fulltext-'):
            continue
        elif tag.startswith('prec-'):
            match = re.fullmatch(r'prec-[0-9]{8}-partial-(.+)', tag)
            parts = match[1].split('-') if match else []
            if not parts or len(set(parts)) != len(parts) or not set(parts) <= set(TARGET_ORDER):
                raise ValueError('RELEASE_HISTORY_INVALID')
            targets.update(parts)
    return targets


def may_publish_partial(current, release_rows):
    current = set(current)
    if not current or not current < set(TARGET_ORDER):
        return False
    return published_targets(release_rows) <= current


def partial_publication_allowed(current, execute=subprocess.run):
    """Fail closed on request errors, stderr, invalid JSON or truncated history."""
    try:
        result = execute(['gh', 'api', '--paginate', '--slurp', 'repos/{owner}/{repo}/releases?per_page=100'], capture_output=True, text=True, timeout=120)
        if result.returncode or result.stderr.strip():
            raise ValueError('RELEASE_HISTORY_REQUEST_FAILED')
        rows = json.loads(result.stdout)
        if isinstance(rows, list) and all(isinstance(page, list) for page in rows):
            rows = [dict(tagName=r['tag_name'], isDraft=r['draft']) for page in rows for r in page]
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        raise ValueError('RELEASE_HISTORY_REQUEST_FAILED') from None
    published_targets(rows)  # distinguish a valid [] from invalid/incomplete history
    return may_publish_partial(current, rows)


def should_publish(manifest):
    inc = manifest.get('incremental')
    migrated = (manifest.get('summary_empty_migrated', 0) > 0
                and manifest.get('summary_empty_completed_date') == manifest.get('date'))
    refreshed = any(refresh_counts(manifest))
    reconciled = manifest.get('reconciliation', {}).get('date') == manifest.get('date')
    if manifest.get('collection_targets') == ['decc']:
        budget = manifest.get('refresh_budget', {})
        reconciled = budget.get('date') == manifest.get('date') and budget.get('updated', 0) > 0
    return not inc or (inc.get('complete', False) and inc.get('recovery', {}).get('complete', True) and (inc['new_documents'] > 0 or refreshed or reconciled or migrated or inc.get('recovery', {}).get('successes', 0) > 0))


def run_committee(summary_state, out, deadline, factory, clock=time.monotonic, min_days=1):
    state, new, ready = 'SKIPPED', 0, False
    try:
        if os.getenv('COMMITTEE_BLOCKED') == 'true':
            state = 'COMMITTEE_CACHE_MISSING'
        elif summary_state in ('COMPLETE', 'PASS_DONE'):
            state = run(out, 'all', max(0, deadline-clock()), factory, clock=clock,
                        min_days=min_days, targets=('decc',))
            path = Path(out) / 'manifest.json'
            if path.exists():
                m = json.loads(path.read_text())
                if m.get('stop_reason') == 'FULL_LISTING_DEFERRED' and os.environ.get('GITHUB_STEP_SUMMARY'):
                    inc = m['incremental']
                    with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as stream:
                        stream.write(f"\n재결례 전체 목록 미룸 · 남은 쪽 {inc['remaining_pages']} · 남은 호출 {inc['remaining_calls']}\n")
                new = m.get('incremental', {}).get('new_documents', len(m['documents']))
                ready = state in ('COMPLETE', 'PASS_DONE') and committee_ready(m)
            if state in ('COMPLETE', 'PASS_DONE') and not ready:
                state = 'PAUSED'
    except DailyLedgerError:
        raise
    except Exception:
        state = 'FAILED'
    if state == 'FAILED':
        print('::warning::COMMITTEE_COLLECTION_FAILED')
        if dest := os.getenv('GITHUB_STEP_SUMMARY'):
            with open(dest, 'a') as stream:
                print('재결례 수집 실패 COMMITTEE_COLLECTION_FAILED', file=stream)
    target = os.environ.get('GITHUB_OUTPUT')
    if target:
        with open(target, 'a') as fh:
            fh.write(f'committee_outcome={state}\ncommittee_complete={str(ready).lower()}\ncommittee_new={new}\n')
    return state


def run_fulltext(state, args, deadline, factory, clock=time.monotonic):
    outcome, count = 'SKIPPED', 0
    try:
        remaining = min(args.fulltext_max_seconds, deadline-clock()-1800)
        if os.environ.get('FULLTEXT_READY', 'success') != 'success':
            outcome = 'FAILED'
        elif state in ('COMPLETE','PASS_DONE') and remaining > 35:
            outcome = collect_fulltext(factory,args.out,args.fulltext_out,deadline-1800,today(),
                                      max_seconds=remaining,budget=int(os.environ.get('FULLTEXT_BUDGET_BYTES','8000000000')))
            delta = json.loads((args.fulltext_out.parent/'fulltext-delta/fulltext-delta/fulltext-delta-manifest.json').read_text())
            if delta['status']=='READY': count=len(delta['documents'])+len(delta['withdrawn'])
    except DailyLedgerError:
        raise
    except Exception:
        outcome='FAILED'
        print('::warning::FULLTEXT_COLLECTION_FAILED')
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'],'a') as fh:
            fh.write(f'fulltext_delta={count}\nfulltext_outcome={outcome}\n')
    return outcome


def report_daily_pause():
    message = '덜 받음(이어 받음) · DAILY_CALL_CAP'
    for variable, line in (('GITHUB_OUTPUT', 'collection_progress=DAILY_CALL_CAP'),
                           ('GITHUB_STEP_SUMMARY', message)):
        if target := os.environ.get(variable):
            with open(target, 'a', encoding='utf-8') as stream:
                stream.write(line + '\n')
    print(f'::notice::{message}')


def report_reconcile(code, *, warning=False):
    print(f'::warning::{code}' if warning else code)
    if target := os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(target, 'a', encoding='utf-8') as stream:
            stream.write(f'\n- {code}\n')


def reconciliation_plan(manifest, day, resume_summary):
    previous = manifest.get('reconciliation', {})
    incremental = manifest.get('incremental', {})
    if not isinstance(previous, dict) or not isinstance(incremental, dict):
        raise ValueError('RECONCILE_STATE_INVALID')
    last = None
    if 'date' in previous:
        value = previous['date']
        if not isinstance(value, str) or not re.fullmatch(r'[0-9]{8}', value):
            raise ValueError('RECONCILE_STATE_INVALID')
        last = date.fromisoformat(value)
        if last > day:
            raise ValueError('RECONCILE_STATE_INVALID')
    if not resume_summary and incremental.get('full_scan') and not incremental.get('reconciled'):
        return True, None
    if last is not None and last.isocalendar()[:2] == day.isocalendar()[:2]:
        return False, None
    if day.weekday() == 6:
        return False, 'RECONCILE_WEEK_SKIPPED'
    if day.weekday() not in (3, 4, 5):
        return False, None
    if resume_summary:
        return False, 'RECONCILE_WAITING RESUME_SUMMARY'
    if manifest_outcome(manifest) not in ('COMPLETE', 'PASS_DONE'):
        return False, 'RECONCILE_WAITING SUMMARY_INCOMPLETE'
    return True, 'RECONCILE_FIRST_START' if last is None else 'RECONCILE_WEEKLY_START'


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--out', type=Path, default=Path('auto/precedent-collection'))
    ap.add_argument('--reconcile-only', action='store_true', help='full catalog listing only; details queued for the next run')
    ap.add_argument('--weekly-reconcile', action='store_true',
                    help='start one full listing per KST week on Thursday through Saturday')
    ap.add_argument('--committee', action='store_true')
    ap.add_argument('--committee-out', type=Path, default=Path('auto/committee-collection'))
    ap.add_argument('--fulltext', action='store_true')
    ap.add_argument('--resume-summary', choices=('COMPLETE', 'PASS_DONE'),
                    help='reuse the completed summary checkpoint matched by the workflow receipt')
    ap.add_argument('--resume-fulltext', action='store_true',
                    help='reuse fulltext completion matched by the workflow receipt')
    ap.add_argument('--fulltext-out', type=Path, default=Path('auto/fulltext-collection'))
    ap.add_argument('--fulltext-max-seconds', type=float, default=7200)
    ap.add_argument('--scope', choices=('tax', 'all'), default='all')
    ap.add_argument('--min-days', type=int, default=1)
    ap.add_argument('--seconds', type=float, default=18000)
    ap.add_argument('--interval', type=float, default=1.0,
                    help='seconds between requests (sequential collector; >= 0.3)')
    ap.add_argument('--export-complete', type=Path, default=None,
                    help='no collection: copy the finished catalogs of --out here and print them')
    ap.add_argument('--finished-targets', action='store_true',
                    help='no collection: only write/print which catalogs of --out could be exported')
    ap.add_argument('--may-publish-partial', help='check release coverage for comma-separated targets; no collection')
    ap.add_argument('--summary', action='store_true', help='offline manifest summary; no collection')
    args = ap.parse_args()
    if (args.resume_summary and args.reconcile_only
            or args.resume_fulltext and not (args.resume_summary and args.fulltext)):
        ap.error('incompatible receipt resume options')
    if args.summary:
        print(json.dumps(summary(args.out), ensure_ascii=False))
        return 0
    if args.may_publish_partial is not None:
        try:
            print('true' if partial_publication_allowed(args.may_publish_partial.split(',')) else 'false')
        except ValueError:
            print('::error::PARTIAL_RELEASE_HISTORY_FAILED')
            return 1
        return 0
    if args.finished_targets:
        path = args.out / 'manifest.json'
        m = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
        targets = finished_targets(m)
        targets = [] if len(targets) == len(TARGET_ORDER) else targets
        write_outputs(outcome(args.out), targets)
        print(json.dumps({'partial_targets': targets}, ensure_ascii=False))
        return 0
    if args.export_complete is not None:
        targets = export_complete(args.out, args.export_complete)
        write_outputs(outcome(args.out), targets)
        print(json.dumps({'partial_targets': targets}, ensure_ascii=False))
        return 0
    credential = os.environ.get('LAW_OC', '')
    if not credential:
        print('LAW_OC_NOT_AVAILABLE')
        write_outputs('FAILED')
        return 1
    if args.fulltext and (not 0 < args.fulltext_max_seconds <= 7200 or not 0 < args.seconds <= 18000):
        print('FULLTEXT_ARGUMENT_INVALID')
        return 1
    # The summary collection keeps its full budget (it is the priority and is still unfinished);
    # only the follow-on decc/fulltext passes stop early so the extra post-steps fit the job timeout.
    started = time.monotonic()
    seconds = args.seconds
    extra = min(args.seconds, 15600) if args.fulltext else min(args.seconds, 16200) if args.committee else args.seconds
    deadline = started + extra
    reconcile = args.reconcile_only
    path = args.out / 'manifest.json'
    if args.weekly_reconcile:
        try:
            scheduled = os.environ.get('COLLECT_KST_DAY')
            day = date.fromisoformat(scheduled) if scheduled else now().date()
            m = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
            automatic, notice = reconciliation_plan(m, day, args.resume_summary)
        except (ValueError, TypeError, AttributeError, RecursionError):
            report_reconcile('RECONCILE_STATE_INVALID')
            write_outputs('FAILED')
            return 1
        if notice and not reconcile:
            report_reconcile(notice, warning=notice == 'RECONCILE_WEEK_SKIPPED')
        reconcile = reconcile or automatic
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a') as fh:
            fh.write(f'reconcile_mode={str(reconcile).lower()}\n')
    try:
        daily = collector_daily_calls(args.out, 'prec', precedent_daily_ceiling, 'PRECEDENT_DAILY_CALLS')
    except (ValueError, DailyLedgerError) as exc:
        print(str(exc))
        write_outputs('FAILED')
        return 1

    def factory(remaining):
        return Client(credential, seconds=remaining, interval=max(1.0, args.interval), daily=daily)

    try:
        state = args.resume_summary or run(args.out, args.scope, seconds, factory, min_days=args.min_days,
                                           reconcile=reconcile)
        write_outputs(state)
        if not reconcile:
            if args.committee:
                run_committee(state, args.committee_out, deadline, factory, min_days=args.min_days)
            if args.fulltext and not args.resume_fulltext:
                run_fulltext('PAUSED' if daily.stopped else state, args, deadline, factory)
        finish_daily_calls(daily)
        if daily.stopped:
            report_daily_pause()
    except DailyLedgerError as exc:
        print(str(exc))
        write_outputs('FAILED')
        return 1
    if reconcile:
        report = summary(args.out)
        print(json.dumps({'outcome': state, **report}, ensure_ascii=False))
        return 1 if state == 'FAILED' else 0
    print(json.dumps({'outcome': state, **summary(args.out)}, ensure_ascii=False))
    return 1 if state == 'FAILED' else 0


if __name__ == '__main__':
    raise SystemExit(main())
