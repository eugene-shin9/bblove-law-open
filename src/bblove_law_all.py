"""Resumable official current-law collection; never logs authenticated URLs."""
import argparse
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from contextlib import contextmanager
from copy import deepcopy
from datetime import date as calendar_date, datetime, timedelta
import fcntl
import hashlib
import json
import os
from operator import itemgetter
from pathlib import Path
import re
import subprocess
import time
import threading
from zoneinfo import ZoneInfo

from bblove_addenda_assets import flatten as flatten_addenda
from bblove_quality import credential_markers
from bblove_storage import strict_json
from bblove_tax_p2_collect import BoundedClient, PilotBlocked
from bblove_law_transport import measured_transport
from bblove_v107_pilot import category, check_date, records, sanitized, text, validate_detail


# How the current edition's body is fetched (recorded per manifest document as `fetch`).
# target=law&MST answered the edition as first promulgated, without amendments promulgated later
# but already in force (probes 2026-11-23); target=eflaw with the catalog 시행일자 answers the text
# in force on that date. Amendments not yet in force (and their 부칙) are not part of that text.
FETCH = 'eflaw-mst-efyd-v1'
# law.go.kr re-merges later amendments under the same MST/시행일자, so a weekly run always
# refetches; only a run resumed within a few days reuses what it already holds.
REUSE_WINDOW = timedelta(days=6)
DAILY_CALL_LIMIT = 3500
DAILY_CALL_CAP = 'DAILY_CALL_CAP'
BUDGET_REASONS = {'COLLECTION_BUDGET_EXHAUSTED', DAILY_CALL_CAP}
LAW_DOCUMENT_FAILURES = {'DETAIL_VALIDATION_FAILED', 'CURRENT_EDITION_MISMATCH'}
# Same as MAX_EDITION_MISMATCH in scripts/build_mcp_assets_official.py.
MAX_EDITION_MISMATCH = 20
CARRY_READ_FAILED = 'ADDENDA_CARRY_READ_FAILED'
CARRY_ERRORS = {CARRY_READ_FAILED, 'ADDENDA_CARRY_WRITE_FAILED'}
DAILY_LEDGER = 'daily-calls.json'
KST = ZoneInfo('Asia/Seoul')
COLLECTION_WEEKDAYS = {
    'law': (0, 1, 2), 'admrul': (1, 2, 3), 'mofe': (2, 3, 4, 5, 6),
    'prec': tuple(range(7)), 'extra': tuple(range(7)),
}
HISTORY_WEEKDAYS = (3, 4, 5, 6)
RESERVATION_TAGGER = 'github-actions[bot] (reservation)'


def now():
    return datetime.now(KST)


def today():
    return datetime.now(KST).strftime('%Y%m%d')


def scheduled_day_changed(day):
    scheduled = os.environ.get('COLLECT_KST_DAY')
    return bool(scheduled and scheduled != day.isoformat())


def stamp():
    return now().isoformat()


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    tmp.replace(path)


def write_raw(path, raw, *, mtime=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    try:
        tmp.write_bytes(raw)
        if mtime is not None:
            os.utime(tmp, ns=(mtime, mtime))
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def daily_limit(value):
    if value is None:
        return DAILY_CALL_LIMIT
    if not re.fullmatch(r'[0-9]{1,4}', value) or not 1 <= int(value) <= DAILY_CALL_LIMIT:
        raise ValueError('LAW_ALL_DAILY_CALLS_INVALID')
    return int(value)


def law_daily_ceiling(day):
    return DAILY_CALL_LIMIT


def ledger_usage(record, day, ceiling=law_daily_ceiling):
    date = calendar_date.fromisoformat(record['date'])
    calls = record['calls']
    if (set(record) != {'date', 'calls'} or record['date'] != date.isoformat() or date > day
            or type(calls) is not int or not 0 <= calls <= ceiling(date)):
        raise ValueError('DAILY_CALL_LEDGER_INVALID')
    return calls if date == day else 0


class DailyLedgerError(RuntimeError):
    """A local or durable reservation could not be confirmed."""


class DailyCalls:
    def __init__(self, out, limit, remote=None, *, filename=DAILY_LEDGER, ceiling=law_daily_ceiling):
        self.path = out / filename
        self.ceiling = ceiling
        self.limit = limit
        self.remote = remote
        self.stopped = False
        self.last_request_start = float('-inf')

    @contextmanager
    def locked(self):
        # Lock the directory so atomic replacement of the ledger cannot split the lock.
        fd = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield fd
        except OSError:
            raise DailyLedgerError('DAILY_CALL_LEDGER_IO_FAILED') from None
        finally:
            if fd is not None:
                os.close(fd)

    def used(self, day, fd):
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return 0
        try:
            return ledger_usage(strict_json(raw), day, self.ceiling)
        except (ValueError, TypeError, KeyError, OverflowError):
            # Fail closed all day, including if the cap is raised on a subsequent run.
            limit = self.ceiling(day)
            self.write(day, limit, fd)
            return limit

    def write(self, day, calls, fd):
        tmp = self.path.with_suffix('.json.tmp')
        with tmp.open('w', encoding='utf-8') as f:
            json.dump({'date': day.isoformat(), 'calls': calls}, f)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(self.path)
        os.fsync(fd)

    def limit_on(self, day):
        return self.limit(day) if callable(self.limit) else self.limit

    def reserve(self, needed=1, *, consume=False):
        with self.locked() as fd:
            while True:
                day = now().date()
                if scheduled_day_changed(day):
                    raise PilotBlocked('COLLECTION_BUDGET_EXHAUSTED')
                used = self.used(day, fd)
                limit = self.limit_on(day)
                if self.remote and limit - used >= needed:
                    persisted = self.remote.reserve(day, used, limit, needed)
                    if persisted > used:
                        self.write(day, persisted, fd)
                        used = persisted
                if self.effective_limit(day) - used < needed:
                    self.stopped = True
                    self.stopped_day = day
                    raise PilotBlocked(DAILY_CALL_CAP)
                if not consume:
                    return
                self.write(day, used + 1, fd)
                # If the write straddles midnight, charge both days before the request.
                if self.remote:
                    self.remote.record(day, used + 1)
                if now().date() == day:
                    return

    def effective_limit(self, day):
        limit = self.limit_on(day)
        remote_limit = getattr(self.remote, 'available_limit', None)
        if remote_limit is not None and self.remote.day == day:
            return min(limit, remote_limit)
        return limit

    def report(self):
        with self.locked() as fd:
            return self.used(now().date(), fd)


class GitHubDailyCalls:
    """Keep the reservation across hosted runners even if a checkpoint cannot be saved."""
    TAG = 'collector-daily-calls'
    # Self-imposed safety ceiling: with the Worker (1,000) and precedent D1 (100), at most 8,000/day.
    PUBLIC_COMBINED_LIMIT = 6900

    def __init__(self, repository, commit, token, *, tag=TAG, ceiling=law_daily_ceiling):
        self.TAG = tag
        self.ceiling = ceiling
        self.repository = repository
        self.commit = commit
        self.token = token
        self.day = None
        self.calls = 0
        self.claimed = False
        self.available_limit = None
        # Only these public collectors share a concurrency group and a KST budget.
        tags = (GitHubDailyCalls.TAG, *(f'{GitHubDailyCalls.TAG}-{s}' for s in ('prec', 'admrul', 'extra')))
        self.peers = (tuple(t for t in tags if t != tag)
                      if repository == 'eugene-shin9/bblove-law-open' and tag in tags else ())

    def api(self, method, path, payload=None):
        cmd = ['gh', 'api', '--method', method, f'repos/{self.repository}/git/{path}']
        body = None
        if payload is not None:
            cmd += ['--input', '-']
            body = json.dumps(payload)
        # Keep the law credential and its egress proxy confined to the collector.
        env = {key: os.environ[key] for key in ('PATH', 'HOME') if key in os.environ}
        env['GH_TOKEN'] = self.token
        try:
            result = subprocess.run(cmd, input=body, text=True, capture_output=True, check=True,
                                    timeout=20, env=env)
            return json.loads(result.stdout)
        except (OSError, ValueError, subprocess.SubprocessError):
            raise DailyLedgerError('DAILY_CALL_REMOTE_LEDGER_FAILED') from None

    def lookup(self, day, *, tag=None, ceiling=None):
        sha, calls, _, _ = self.lookup_state(day, tag=tag, ceiling=ceiling)
        return sha, calls

    def lookup_state(self, day, *, tag=None, ceiling=None):
        tag = tag or self.TAG
        ceiling = ceiling or self.ceiling
        refs = self.api('GET', f'matching-refs/tags/{tag}')
        try:
            if not isinstance(refs, list):
                raise ValueError('DAILY_CALL_REMOTE_REFS_INVALID')
            ref = next((r for r in refs if r['ref'] == f'refs/tags/{tag}'), None)
            if ref is None:
                return None, 0, False, None
            sha = ref['object']['sha']
            obj = self.api('GET', f'tags/{sha}')
            try:
                record = strict_json(obj['message'].encode())
                calls = ledger_usage(record, day, ceiling)
            except (AttributeError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
                stamp = datetime.fromisoformat(obj['tagger']['date'].replace('Z', '+00:00'))
                if stamp.tzinfo is None:
                    raise ValueError
                written = stamp.astimezone(KST).date()
                if written > day:
                    raise ValueError
                # A corrupt peer cannot establish any remaining shared allowance.
                exhausted = ceiling(day) if tag == self.TAG else self.PUBLIC_COMBINED_LIMIT
                return sha, exhausted if written == day else 0, False, written
            reserved = (record['date'] == day.isoformat()
                        and (obj.get('tagger') or {}).get('name') == RESERVATION_TAGGER)
            return sha, calls, reserved, calendar_date.fromisoformat(record['date'])
        except (AttributeError, ValueError, TypeError, KeyError, OverflowError):
            raise DailyLedgerError('DAILY_CALL_REMOTE_LEDGER_INVALID') from None

    def publish(self, day, calls, previous, *, reserved=False):
        # The workflow concurrency group serializes writers across runner lifetimes.
        tag = self.api('POST', 'tags', {
            'tag': self.TAG, 'message': json.dumps({'date': day.isoformat(), 'calls': calls}),
            'object': self.commit, 'type': 'commit',
            'tagger': {'name': RESERVATION_TAGGER if reserved else 'github-actions[bot]',
                       'email': 'github-actions[bot]@users.noreply.github.com'},
        })
        if previous:
            self.api('PATCH', f'refs/tags/{self.TAG}', {'sha': tag['sha'], 'force': True})
        else:
            self.api('POST', 'refs', {'ref': f'refs/tags/{self.TAG}', 'sha': tag['sha']})
        return tag['sha']

    def reserve(self, day, used, limit, needed):
        if day != self.day:
            self.settle()
            previous, persisted = self.lookup(day)
            available = limit
            if self.peers:
                history = 500 if day.weekday() in HISTORY_WEEKDAYS else 0
                peer_calls = sum(self.lookup(day, tag=t, ceiling=law_daily_ceiling)[1]
                                 for t in self.peers)
                available = max(0, min(limit, self.PUBLIC_COMBINED_LIMIT - history - peer_calls))
            self.previous, self.day, self.calls = previous, day, max(persisted, used)
            self.available_limit = available
        limit = min(limit, self.available_limit)
        start = max(self.calls, used)
        if not self.claimed and limit - start >= needed:
            # Reserve the whole available balance before the first possible transport.
            # An interrupted run keeps this pessimistic balance on GitHub.
            self.previous = self.publish(day, limit, self.previous, reserved=True)
            self.claimed = True
        return start

    def record(self, day, calls):
        if self.day == day and self.claimed:
            self.calls = calls

    def settle(self):
        if self.claimed:
            self.publish(self.day, self.calls, self.previous)
            self.claimed = False


def collector_daily_calls(out, suffix, ceiling, setting):
    override = os.environ.get(setting)
    if override is not None and (not re.fullmatch(r'[0-9]{1,4}', override) or int(override) < 1):
        raise ValueError(f'{setting}_INVALID')

    def limit(day):
        return min(ceiling(day), int(override)) if override is not None else ceiling(day)

    token = os.environ.pop(f'{setting}_GITHUB_LEDGER_TOKEN', '')
    if os.environ.get('GITHUB_ACTIONS') == 'true' and not token:
        raise DailyLedgerError('DAILY_CALL_REMOTE_LEDGER_REQUIRED')
    remote = (GitHubDailyCalls(os.environ['GITHUB_REPOSITORY'], os.environ['GITHUB_SHA'], token,
                               tag=f'{GitHubDailyCalls.TAG}-{suffix}', ceiling=ceiling) if token else None)
    return DailyCalls(out, limit, remote, filename=f'daily-calls-{suffix}.json', ceiling=ceiling)


def finish_daily_calls(daily):
    if daily.remote:
        daily.remote.settle()
    target = os.environ.get('GITHUB_STEP_SUMMARY')
    if target:
        with daily.locked() as fd:
            day = daily.stopped_day if daily.stopped else now().date()
            used = daily.used(day, fd)
            limit = daily.effective_limit(day)
            if daily.remote and daily.remote.day != day:
                _, persisted = daily.remote.lookup(day)
                used = max(used, persisted)
        reason = f' ({DAILY_CALL_CAP})' if daily.stopped else ''
        with open(target, 'a', encoding='utf-8') as fh:
            fh.write(f'\n법제처 호출 장부 ({day} KST) · 오늘 {used}/{limit}{reason}\n')


def budget_reason(exc):
    if isinstance(exc, PilotBlocked) and str(exc) in BUDGET_REASONS:
        return str(exc)


def started_this_week(manifest, current):
    try:
        started = datetime.fromisoformat(manifest.get('started_at'))
    except (TypeError, ValueError):
        return False
    return (started.tzinfo is not None and
            started.astimezone(KST).date().isocalendar()[:2] == current.date().isocalendar()[:2])


FAILURE_RECEIPT = 'publication-failure.json'


def failed_bodies(out, manifest):
    failed = []
    for entry in manifest.get('documents', []):
        if entry.get('status') != 'SUCCESS':
            continue
        try:
            _, raw = backfill_raw(out, entry)
            _, _, warnings = validate_raw(raw, entry['row'], manifest['date'], with_warnings=True,
                                          fetch=entry.get('fetch'))
            if warnings != entry.get('warnings', []):
                raise ValueError('VALIDATION_WARNINGS_MISMATCH')
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            failed.append(entry['id'])
    return failed


def repair_ids(out):
    receipt = out / FAILURE_RECEIPT
    if not receipt.exists():
        return set()
    state = strict_json(receipt.read_bytes())
    if state['manifest'] != hashlib.sha256((out / 'manifest.json').read_bytes()).hexdigest():
        return set()
    return set(state['ids'])


def resume_not_needed(manifest, current):
    if manifest.get('status') != 'COMPLETE':
        return False
    try:
        completed = datetime.fromisoformat(manifest.get('completed_at'))
    except (TypeError, ValueError):
        return False
    if completed.tzinfo is None:
        return False
    monday = (current - timedelta(days=current.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    return monday <= completed <= current


# 대법원규칙(민사소송규칙·가사소송규칙·부동산등기규칙 등): 소장·신청서의 기재사항·첨부서류가 여기 있다.
COURT_RULE = '대법원규칙'
NEW_LAW_SLOTS = {'헌법': '법률', '감사원규칙': '시행규칙', '헌법재판소규칙': '시행규칙'}


def additional_law_kind(row):
    kind = row.get('법령구분명') if isinstance(row, dict) else None
    return kind if isinstance(kind, str) and kind in NEW_LAW_SLOTS else ''


def supported(row):
    kind = text(row, '법령구분명')
    return (kind in {'법률', '대통령령', '총리령', '부령', COURT_RULE}
            or bool(additional_law_kind(row)) or kind.endswith('부령'))


def collection_category(row):
    """Keep the exact collection categories that V1.07 classifies as '기타'."""
    kind = text(row, '법령구분명')
    return COURT_RULE if kind == COURT_RULE else additional_law_kind(row) or category(row)


class Client:
    """Three bounded in-flight requests, per-thread spacing and shared cooldown."""
    def __init__(self, credential, seconds=3500, transport=None, interval=.3, daily=None):
        self.credential = credential
        # Minimum spacing between request starts per thread (law.go.kr may stop answering heavy callers).
        self.interval = max(.3, float(interval))
        self.deadline = time.monotonic() + min(seconds, 3500)
        self.transport = transport or measured_transport
        self.calls = 0
        self.daily = daily
        self.scheduled = daily is not None and bool(os.environ.get('COLLECT_KST_DAY'))
        self.lock = threading.Lock()
        self.slots = threading.BoundedSemaphore(3)
        self.local = threading.local()
        self.cooldown_until = 0
        self.stats = Counter()

    def metrics(self):
        with self.lock:
            stats = dict(self.stats)
            calls = stats.get('transport_samples', 0)
            timed = stats.get('timed_samples', 0)
            return {**stats, 'api_calls': self.calls,
                    'mean_request_seconds': stats.get('transport_seconds', 0) / calls if calls else None,
                    'mean_network_seconds': stats.get('network_seconds', 0) / timed if timed else None,
                    'mean_process_overhead_seconds': stats.get('process_overhead_seconds', 0) / timed if timed else None}

    def _transport(self, request, timeout):
        start = time.monotonic()
        timing = None
        try:
            response = self.transport(request, timeout)
            timing = getattr(response, 'bblove_timing', None)
            return response
        except Exception as exc:
            timing = getattr(exc, 'bblove_timing', None)
            raise
        finally:
            with self.lock:
                self.stats['transport_samples'] += 1
                self.stats['transport_seconds'] += time.monotonic() - start
                if timing:
                    self.stats['timed_samples'] += 1
                    for key in ('network_seconds', 'process_overhead_seconds'):
                        self.stats[key] += timing[key]

    def _admit(self):
        while True:
            with self.lock:
                now = time.monotonic()
                delay = max(0, self.cooldown_until - now,
                            getattr(self.local, 'last', 0) + self.interval - now)
                if self.scheduled:
                    delay = max(delay, self.daily.last_request_start + 1 - now)
                if now + delay + 32 >= self.deadline or self.calls >= 30000:
                    raise PilotBlocked('COLLECTION_BUDGET_EXHAUSTED')
                if delay <= 0:
                    if self.daily:
                        self.daily.reserve(consume=True)
                        now = time.monotonic()
                        if now + 32 >= self.deadline:
                            raise PilotBlocked('COLLECTION_BUDGET_EXHAUSTED')
                    self.calls += 1
                    self.local.last = now
                    if self.scheduled:
                        # Successive precedent slices and subcollectors share this ledger.
                        self.daily.last_request_start = now
                    return
            time.sleep(delay)

    def get(self, endpoint, params, *, original=False, attempts=4):
        for attempt in range(attempts):
            with self.slots:
                self._admit()
                with self.lock:
                    key = 'detail_request_attempts' if endpoint == 'lawService.do' else 'catalog_request_attempts'
                    self.stats[key] += 1
                client = BoundedClient(self.credential, self._transport, request_limit=1)
                try:
                    doc, raw, _ = client.json(endpoint, params, 'full-law-request')
                    if original:
                        client.original_safe(raw)
                        clean, _ = sanitized(doc, self.credential)
                        if clean != doc or credential_markers(raw):
                            raise PilotBlocked('CREDENTIAL_BEARING_ORIGINAL_NOT_PERSISTED')
                    else:
                        doc, _ = sanitized(doc, self.credential)
                    return doc, raw if original else None
                except (PilotBlocked, ValueError):
                    code = client.receipts[-1].get('http_status') if client.receipts else None
                    if code == 429 or (isinstance(code, int) and 500 <= code < 600):
                        with self.lock:
                            self.cooldown_until = max(self.cooldown_until, time.monotonic() + 2 ** attempt)
                            self.stats['global_backoffs'] += 1
                    if attempt == attempts - 1:
                        raise PilotBlocked('REQUEST_FAILED_AFTER_RETRIES') from None
            delay = 2 ** attempt
            if time.monotonic() + delay + 32 >= self.deadline:
                raise PilotBlocked('COLLECTION_BUDGET_EXHAUSTED') from None
            time.sleep(delay)


def catalog(client, date, progress=None):
    rows, seen, total = [], set(), None
    observed, rejected = Counter(), Counter()
    added = dict.fromkeys(NEW_LAW_SLOTS, 0)
    for page in range(1, 1001):
        doc, _ = client.get('lawSearch.do', {'target': 'law', 'nw': '3',
                            'display': 100, 'page': page, 'sort': 'lasc'})
        root = doc.get('LawSearch', {})
        count = int(text(root, 'totalCnt'))
        if count <= 0 or (total is not None and count != total):
            raise ValueError('CATALOG_COUNT_CHANGED')
        total = count
        batch = records(root.get('law'))
        if not batch or (isinstance(root.get('law'), list) and len(batch) != len(root['law'])):
            raise ValueError('CATALOG_PAGE_INVALID')
        for row in batch:
            lid, mst = text(row, '법령ID'), text(row, '법령일련번호')
            if not re.fullmatch(r'\d{6}', lid) or not mst.isdigit() or lid in seen:
                raise ValueError('CATALOG_ID_INVALID_OR_DUPLICATE')
            seen.add(lid)
            kind = text(row, '법령구분명')
            observed[kind if re.fullmatch(r'[가-힣· ]{1,30}', kind) else '기타'] += 1
            if supported(row):
                added_kind = additional_law_kind(row)
                reason = 'CATALOG_DATE_INVALID'
                try:
                    check_date(text(row, '시행일자'), 'catalog', date)
                    check_date(text(row, '공포일자'), 'publication', date)
                    reason = 'CATALOG_NOT_CURRENT'
                    if text(row, '현행연혁코드') not in {'현행', '3'}:
                        raise ValueError(reason)
                    reason = 'CATALOG_TITLE_MISSING'
                    if not text(row, '법령명한글', '법령명_한글'):
                        raise ValueError(reason)
                except ValueError:
                    if not added_kind:
                        raise
                    rejected[reason] += 1
                    continue
                if added_kind:
                    added[added_kind] += 1
                rows.append(row)
        if len(seen) == total:
            if progress is not None:
                progress.update(law_kinds_added=added, law_kinds_observed=dict(observed),
                                law_kinds_rejected=dict(rejected))
            return rows, total
        if len(seen) > total or len(batch) != 100:
            raise ValueError('CATALOG_INCOMPLETE')
    raise ValueError('CATALOG_PAGE_LIMIT')


def grouping(rows):
    laws = {text(r, '법령ID'): text(r, '법령명한글', '법령명_한글')
            for r in rows if category(r) == '법률'}
    names = set(laws.values())
    result, paths = {}, set()
    # Allocate existing paths first, even when a new kind has a lower ID.
    for row in sorted(rows, key=lambda r: (bool(additional_law_kind(r)), text(r, '법령ID'))):
        title = text(row, '법령명한글', '법령명_한글')
        kind = collection_category(row)
        parent = text(row, '상위법령ID', '상위법령아이디')
        base = re.sub(r'\s+시행(?:령|규칙)$', '', title)
        group = laws.get(parent) or (base if base in names else title)
        group = re.sub(r'[/\\\x00-\x1f]', '_', group)
        if group in {'', '.', '..'}:
            raise ValueError('GROUP_NAME_INVALID')
        # A court rule is stored in the rule slot; its exact 법령구분명 stays in the document (kc).
        slot = {'법률': '법률', '대통령령': '시행령', '총리령·부령': '시행규칙',
                COURT_RULE: '시행규칙', **NEW_LAW_SLOTS}[kind]
        if len(group.encode('utf-8')) > 180:
            group = group[:40] + '_' + hashlib.sha1(group.encode('utf-8')).hexdigest()[:10]
        path = f'{group}/{slot}.json'
        if path in paths:
            group = f'{title} [{text(row, "법령ID")}]'
            group = re.sub(r'[/\\\x00-\x1f]', '_', group)
            path = f'{group}/{slot}.json'
        if path in paths:
            raise ValueError('GROUP_PATH_COLLISION')
        paths.add(path)
        result[text(row, '법령ID')] = (group, slot, path)
    return result


def safe_detail(exc, credential=''):
    """Keep validator messages, but never authenticated URLs or credential values."""
    message, _ = sanitized(str(exc), credential)
    message = re.sub(r'https?://[^\s<>"\']+', '[URL REDACTED]', message)
    return message[:1000]


def validate_detail_all(doc, row, date, fetch=None):
    """Validate a projection using V1.07; never mutate the official document.

    Only whitespace-equivalent names, duplicate article numbers and explicitly
    marked empty deleted articles are warnings. IDs/dates/content loss are not.
    Duplicate originals stay in the asset in source order; none are discarded.
    """
    try:
        return validate_detail(doc, row, date), []
    except ValueError:
        pass
    projected = deepcopy(doc)
    law = projected.get('법령')
    basic = law.get('기본정보') if isinstance(law, dict) else None
    if not isinstance(basic, dict):
        return validate_detail(projected, row, date), []
    warnings = []
    expected = text(row, '법령명한글', '법령명_한글')
    actual = text(basic, '법령명_한글', '법령명한글')
    if expected and expected != actual and re.sub(r'\s+', '', expected) == re.sub(r'\s+', '', actual):
        basic['법령명_한글'] = expected
        warnings.append({'code': 'title_whitespace_difference',
                         'detail': 'detail: title/ID/effective date mismatch'})
    # Catalog row and detail can carry different 시행일자 for the same 법령ID/MST
    # (e.g. 부칙상 일부 시행). Accept only when the ID matches and the detail's own
    # date is a real, already-effective date; the asset then shows the detail's date.
    exp_date, act_date = text(row, '시행일자'), text(basic, '시행일자')
    # The catalog (현행, nw=3) is authoritative that this MST is the current edition.
    # A detail date after today means some provisions take effect later (부칙 일부 시행);
    # the edition itself is still current, so keep it and surface both dates.
    if (exp_date != act_date and text(row, '법령ID') == text(basic, '법령ID')
            and re.fullmatch(r'\d{8}', act_date or '')):
        try:
            check_date(act_date, 'detail effective date')
        except ValueError:
            pass
        else:
            basic['시행일자'] = exp_date
            warnings.append({'code': 'detail_date_after_today' if act_date > date
                             else 'effective_date_differs_from_catalog',
                             'catalog': exp_date, 'detail': act_date, **({'fetch': fetch} if fetch else {})})
    section = law.get('조문')
    units = section.get('조문단위') if isinstance(section, dict) else None
    parsed = records(units)
    if isinstance(units, list) and len(parsed) != len(units):
        return validate_detail(projected, row, date), []
    article_units = [u for u in parsed if text(u, '조문여부') not in {'N', '전문'}]
    fresh = max([int(text(u, '조문번호')) for u in article_units
                 if re.fullmatch(r'[0-9]+', text(u, '조문번호'))] or [0]) + 1
    seen = set()
    for index, unit in enumerate(article_units):
        no, sub = text(unit, '조문번호'), text(unit, '조문가지번호') or '0'
        valid = (re.fullmatch(r'[0-9]+', no) and re.fullmatch(r'[0-9]+', sub)
                 and not isinstance(unit.get('조문가지번호'), (dict, list)))
        if not valid:
            continue  # V1.07 still rejects malformed identifiers below.
        key = (int(no), int(sub))
        number = f'제{key[0]}조' + (f'의{key[1]}' if key[1] else '')
        if not text(unit, '조문내용'):
            deleted = (text(unit, '조문제목') == '삭제' or text(unit, '조문삭제여부') in {'Y', '삭제'})
            if deleted and (unit.get('조문내용') is None or
                            isinstance(unit.get('조문내용'), str) and not unit['조문내용'].strip()):
                # Validation projection only. Asset body remains the original empty string.
                unit['조문내용'] = '삭제'
                warnings.append({'code': 'empty_deleted_article', 'article_index': index,
                                 'article': number, 'detail': 'detail: empty article text'})
        if key in seen:
            warnings.append({'code': 'duplicate_article_identifier', 'article_index': index,
                             'article': number, 'detail': 'detail: duplicate article identifier'})
            # Unique number only in the projection, after validating original syntax.
            unit['조문번호'], unit['조문가지번호'] = str(fresh), '0'
            fresh += 1
        seen.add(key)
    return validate_detail(projected, row, date), warnings


def validate_raw(raw, row, date, *, with_warnings=False, fetch=None):
    if credential_markers(raw):
        raise ValueError('CREDENTIAL_MARKER')
    doc = strict_json(raw)
    count, warnings = validate_detail_all(doc, row, date, fetch)
    basic = doc['법령']['기본정보']
    if text(basic, '공포일자') != text(row, '공포일자'):
        raise ValueError('PUBLICATION_MISMATCH')
    check_date(text(basic, '공포일자'), 'publication', date)
    return (doc, count, warnings) if with_warnings else (doc, count)


def collection_complete(documents):
    return bool(documents) and all(e.get('status') in {'SUCCESS', 'FAILED'} and
        e.get('reason') not in BUDGET_REASONS | CARRY_ERRORS for e in documents)


def safe_reason(reason):
    return reason if isinstance(reason, str) and re.fullmatch(r'[A-Z_]{1,40}', reason) else 'UNKNOWN'


def partial_collection_outcome(documents, document_failure_reasons):
    """Classify a checkpoint independently of whether collection is complete."""
    document_failures = Counter()
    run_failures = Counter()
    pending = 0
    for entry in documents:
        status = entry.get('status')
        if status in {'SUCCESS', 'PENDING'}:
            pending += status == 'PENDING'
            continue
        reason = entry.get('reason')
        if status != 'FAILED' or not isinstance(reason, str) or not reason:
            run_failures['UNKNOWN'] += 1
        elif reason in document_failure_reasons:
            document_failures[reason] += 1
        elif reason not in BUDGET_REASONS:
            run_failures[reason] += 1
    count = sum(document_failures.values())
    limit = max(5, (len(documents) + 99) // 100)
    counts = {'document_failures': count, 'limit': limit, 'pending': pending}
    if not documents:
        return 'RUN_FAILURE UNKNOWN', counts
    if run_failures:
        reason = min(run_failures, key=lambda reason: (-run_failures[reason], reason))
        return f'RUN_FAILURE {safe_reason(reason)}', counts
    if count > limit or document_failures['CURRENT_EDITION_MISMATCH'] > MAX_EDITION_MISMATCH:
        return 'DOCUMENT_FAILURES_OVER_LIMIT', counts
    return 'PARTIAL_BUDGET', counts


def failure_report(documents):
    return [{'title': e['title'], 'mst': e['mst'], 'reason': e.get('reason', 'UNKNOWN'),
             'detail': e.get('detail', e.get('reason', 'UNKNOWN'))}
            for e in documents if e.get('status') == 'FAILED']


def failure_distribution(documents):
    result = {}
    for entry in failure_report(documents):
        detail = entry['detail']
        item = result.setdefault(detail, {'count': 0, 'examples': []})
        item['count'] += 1
        if len(item['examples']) < 5:
            item['examples'].append({'title': entry['title'], 'mst': entry['mst']})
    return result


def repeal_only(raw):
    """Only a single non-article preamble containing the repeal declaration."""
    law = strict_json(raw).get('법령', {})
    section = law.get('조문', {}) if isinstance(law, dict) else {}
    units = records(section.get('조문단위')) if isinstance(section, dict) else []
    return (len(units) == 1 and text(units[0], '조문여부') in {'N', '전문'}
            and '이를 폐지한다' in text(units[0], '조문내용'))


def validate_fallback(raw, original, entry, date):
    doc, count, warnings = validate_raw(raw, entry['row'], date, with_warnings=True)
    law = doc['법령']
    previous = strict_json(original)['법령']
    # DRF normally omits MST: bind the same-MST request to the original edition
    # via 법령키 (ID + promulgation date + number), never interpret it as MST.
    mst = text(law, '법령일련번호') or text(law['기본정보'], '법령일련번호')
    if mst and mst != entry['mst']:
        raise ValueError('EFLAW_MST_MISMATCH')
    if not mst:
        key = text(law, '법령키')
        if not key or key != text(previous, '법령키'):
            raise ValueError('EFLAW_EDITION_MISMATCH')
        for field in ('법령ID', '공포일자', '공포번호'):
            if text(law['기본정보'], field) != text(previous['기본정보'], field):
                raise ValueError('EFLAW_EDITION_MISMATCH')
    if count < 1:
        raise ValueError('EFLAW_ARTICLES_MISSING')
    return count, warnings


class EditionMismatch(ValueError):
    """The fetched body is not the catalog's current edition."""


def fetch_params(entry):
    return {'target': 'eflaw', 'MST': entry['mst'], 'efYd': entry['effective']}


def recent(collected_at, current=None):
    try:
        then = datetime.fromisoformat(collected_at)
    except (TypeError, ValueError):
        return False
    if then.tzinfo is None:
        return False
    return timedelta(0) <= (current or now()) - then <= REUSE_WINDOW


def reusable(old, row):
    """A receipt may stand in for a fetch only if it used this method, this edition and is recent."""
    return (old.get('fetch') == FETCH and old.get('mst') == text(row, '법령일련번호')
            and old.get('effective') == text(row, '시행일자') and recent(old.get('collected_at')))


def _promulgation_number(value):
    value = str(value or '').strip()
    return str(int(value)) if value.isdigit() else value


def bind_current(raw, entry):
    """Tie the response to the catalog row; never rewrite it to the catalog's values.

    Shapes that cannot be read are left to validate_raw (DETAIL_VALIDATION_FAILED).
    """
    try:
        law = strict_json(raw).get('법령')
        basic = law.get('기본정보')
    except Exception:
        return
    if not isinstance(basic, dict):
        return
    row = entry['row']
    def mismatch(field, catalog, detail):
        raise EditionMismatch(f'{field}: catalog={str(catalog)[:40]} detail={str(detail)[:40]}')
    if text(basic, '법령ID') != text(row, '법령ID'):
        mismatch('id', text(row, '법령ID'), text(basic, '법령ID'))
    outer, inner = text(law, '법령일련번호'), text(basic, '법령일련번호')
    if outer and inner and outer != inner:
        raise EditionMismatch(f'mst: outer={outer[:40]} basic={inner[:40]}')
    mst = outer or inner
    if mst:
        if mst != text(row, '법령일련번호'):
            mismatch('mst', text(row, '법령일련번호'), mst)
    else:
        # DRF omits 법령일련번호 in bodies (probes): bind by promulgation date and number instead.
        if text(basic, '공포일자') != text(row, '공포일자'):
            mismatch('published', text(row, '공포일자'), text(basic, '공포일자'))
    number = _promulgation_number(text(basic, '공포번호'))
    expected = _promulgation_number(text(row, '공포번호'))
    if (number and number != expected) or (not number and not mst):
        mismatch('number', expected, number)
    if text(basic, '시행일자') != text(row, '시행일자'):
        mismatch('effective', text(row, '시행일자'), text(basic, '시행일자'))


CARRY_FIELDS = ('carried_addenda', 'carried_addenda_sha256')


def carry_path(raw_path, lid):
    return raw_path.with_suffix(f'.{lid}.carry.json')


def addenda_units(raw, lid=None):
    law = strict_json(raw).get('법령')
    if not isinstance(law, dict) or (lid is not None and text(law.get('기본정보'), '법령ID') != lid):
        return []
    section = law.get('부칙')
    return records(section.get('부칙단위')) if isinstance(section, dict) else []


def addenda_key(unit):
    return text(unit, '부칙공포일자'), text(unit, '부칙공포번호')


def addenda_keys(raw):
    return Counter(map(addenda_key, addenda_units(raw)))


def dropped_addenda(old_raw, new_raw, lid):
    """공포일자/공포번호 of addenda in the previous RAW of the same 법령ID but not in the new one."""
    try:
        old = strict_json(old_raw).get('법령')
        if text(old.get('기본정보'), '법령ID') != lid:
            return None
        gone = addenda_keys(old_raw) - addenda_keys(new_raw)
    except Exception:
        return None
    return [f'{date}/{number}' for date, number in sorted(gone.elements())]


class CarryReadError(ValueError):
    pass


def check_carry_receipt(entry, units, raw):
    if type(entry.get('carried_addenda')) is not int or entry['carried_addenda'] != len(units) or not units:
        raise CarryReadError('ADDENDA_CARRY_COUNT_MISMATCH')
    if entry.get('carried_addenda_sha256') != hashlib.sha256(raw).hexdigest():
        raise CarryReadError('ADDENDA_CARRY_HASH_MISMATCH')


def has_carry_receipt(entry):
    return any(key in entry for key in CARRY_FIELDS)


def read_carry(path, entry, *, restore_missing=False):
    recorded = has_carry_receipt(entry)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        if recorded and not restore_missing:
            raise CarryReadError('ADDENDA_CARRY_MISSING') from None
        return [], b''
    if not recorded:
        raise CarryReadError('ADDENDA_CARRY_RECEIPT_MISSING')
    if credential_markers(raw):
        raise ValueError('ADDENDA_CARRY_AUTH_MARKER')
    sidecar = strict_json(raw)
    if (not isinstance(sidecar, dict) or type(sidecar.get('schema')) is not int or sidecar['schema'] != 1
            or sidecar.get('id') != entry['id'] or not isinstance(sidecar.get('units'), list)
            or any(not isinstance(item, dict) or not isinstance(item.get('unit'), dict)
                   for item in sidecar['units'])):
        raise ValueError('ADDENDA_CARRY_SHAPE_INVALID')
    check_carry_receipt(entry, sidecar['units'], raw)
    return sidecar['units'], raw


def carry_receipt(entry, units, raw):
    for key in CARRY_FIELDS:
        entry.pop(key, None)
    if units:
        entry.update(carried_addenda=len(units), carried_addenda_sha256=hashlib.sha256(raw).hexdigest())


def carry_body(unit):
    return re.sub(r'\s+', '', flatten_addenda(unit.get('부칙내용')))


def carry_signature(unit):
    return addenda_key(unit), carry_body(unit)


def correctly_numbered_bodies(signatures):
    bodies = set()
    for (_, number), body in signatures:
        header = re.match(r'^(?:부칙(?:\([^<]*\))?)?<제([0-9]+)호', body)
        if header and _promulgation_number(header[1]) == _promulgation_number(number):
            bodies.add(body)
    return bodies


def unmatched_carry(old_units, new_units, confirmed_bodies=()):
    """Match each new unit at most once, across both sources of old units."""
    remaining_old = list(range(len(old_units)))
    remaining_new = list(range(len(new_units)))
    # Exact key and body first, then key only, then nonempty body under a changed key.
    for match_by in (tuple, itemgetter(0), lambda signature: signature[1] or None):
        available = defaultdict(deque)
        for index in remaining_new:
            key = match_by(new_units[index])
            if key is not None:
                available[key].append(index)
        unmatched, used = [], set()
        for index in remaining_old:
            key = match_by(old_units[index])
            if available[key]:
                used.add(available[key].popleft())
            elif old_units[index][1] not in confirmed_bodies:
                # A confirmed body can reserve its exact match, but needs no fallback match.
                unmatched.append(index)
        remaining_old = unmatched
        remaining_new = [index for index in remaining_new if index not in used]
    return set(remaining_old)


def carry_item(unit, date, collected_at):
    return {'key': '/'.join(addenda_key(unit)), 'unit': unit,
            'first_missing': date, 'from_collected_at': collected_at}


def unique_carry(items):
    by_unit = {}
    for item in items:
        by_unit.setdefault(json.dumps(item['unit'], ensure_ascii=False), item)
    return list(by_unit.values())


def merge_carry(previous, older, newer, date, collected_at, *, prune=True):
    old_units = list(map(carry_signature, older + [item['unit'] for item in previous]))
    new_units = list(map(carry_signature, newer))
    missing = unmatched_carry(old_units, new_units, correctly_numbered_bodies(new_units))
    kept = [item for index, item in enumerate(previous, len(older)) if not prune or index in missing]
    kept.extend(carry_item(unit, date, collected_at) for index, unit in enumerate(older) if index in missing)
    return unique_carry(kept)


def encode_carry(entry, units):
    raw = (json.dumps({'schema': 1, 'id': entry['id'], 'units': units},
                      ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    if credential_markers(raw):
        raise ValueError('ADDENDA_CARRY_AUTH_MARKER')
    return raw


def persist_carry(path, entry, previous_raw, units):
    raw = encode_carry(entry, units) if units else b''
    if raw:
        if raw != previous_raw:
            write_raw(path, raw)
    elif previous_raw:
        path.unlink()
    carry_receipt(entry, units, raw)
    return raw


def prior_addenda(raw, lid):
    try:
        return addenda_units(raw, lid)
    except (AttributeError, ValueError, RecursionError):
        return []


def raw_collected_at(path, raw, entry):
    collected_at = entry.get('collected_at')
    if entry.get('sha256') == hashlib.sha256(raw).hexdigest() and isinstance(collected_at, str):
        try:
            if datetime.fromisoformat(collected_at).tzinfo is not None:
                return collected_at
        except ValueError:
            pass
    return datetime.fromtimestamp(path.stat().st_mtime, KST).isoformat()


def backfill_raw(root, entry):
    path = (root / entry['path']).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError('UNSAFE_RAW_PATH')
    raw = path.read_bytes()
    if entry.get('sha256') != hashlib.sha256(raw).hexdigest():
        raise ValueError('RAW_HASH_MISMATCH')
    return path, raw


def restore_carry(entry, old, source_units, source_raw, older, newer, date, collected_at):
    if source_raw and all(old.get(key) == entry.get(key) for key in CARRY_FIELDS):
        units, raw = source_units, source_raw
    else:
        # Reproduce the original receipt with the matching rules used before filtering.
        missing = unmatched_carry(list(map(carry_signature, older)), list(map(carry_signature, newer)))
        units = [carry_item(unit, date, collected_at) for index, unit in enumerate(older) if index in missing]
        raw = encode_carry(entry, units) if units else b''
        try:
            check_carry_receipt(entry, units, raw)
        except CarryReadError:
            # A lost sidecar may also have been written after the filtering change.
            units = merge_carry([], older, newer, date, collected_at)
            raw = encode_carry(entry, units) if units else b''
    check_carry_receipt(entry, units, raw)
    confirmed_bodies = correctly_numbered_bodies(map(carry_signature, newer))
    filtered = unique_carry(item for item in units if carry_body(item['unit']) not in confirmed_bodies)
    if filtered != units:
        raw = encode_carry(entry, filtered) if filtered else b''
    return filtered, raw


def backfill_carry(out, source):
    manifest_path = out / 'manifest.json'
    manifest_raw = manifest_path.read_bytes()
    manifest = strict_json(manifest_raw)
    previous = strict_json((source / 'manifest.json').read_bytes())
    if check_date(previous['date'], 'source collection') > check_date(manifest['date'], 'current collection'):
        raise ValueError('ADDENDA_CARRY_SOURCE_NEWER')
    previous_entries = {entry['id']: entry for entry in previous['documents']
                        if entry['status'] == 'SUCCESS' or entry.get('raw_status') == 'SUCCESS'}
    changes, failed = [], []
    for entry in manifest['documents']:
        lid = entry['id']
        old = previous_entries.get(lid)
        eligible = old is not None and (entry['status'] == 'SUCCESS' or entry.get('raw_status') == 'SUCCESS')
        path = (out / entry['path']).resolve()
        if not path.is_relative_to(out.resolve()):
            raise ValueError('UNSAFE_RAW_PATH')
        sidecar = carry_path(path, lid)
        try:
            carried, carried_raw = read_carry(sidecar, entry, restore_missing=eligible)
            if not eligible:
                continue
            old_path, old_raw = backfill_raw(source, old)
            source_units, source_carry = read_carry(carry_path(old_path, lid), old)
            restoring = not carried_raw and has_carry_receipt(entry)
            older = addenda_units(old_raw, lid)
            if not older and not carried_raw and not restoring:
                continue
            _, raw = backfill_raw(out, entry)
            if text(strict_json(raw).get('법령', {}).get('기본정보'), '법령ID') != lid:
                raise ValueError('ADDENDA_CARRY_RAW_ID_MISMATCH')
            newer = addenda_units(raw, lid)
            collected_at = raw_collected_at(old_path, old_raw, old)
            if restoring:
                units, replacement = restore_carry(entry, old, source_units, source_carry,
                                                   older, newer, manifest['date'], collected_at)
            else:
                units = merge_carry(carried, older, newer, manifest['date'], collected_at)
                if units == carried:
                    continue
                replacement = encode_carry(entry, units) if units else b''
            carry_receipt(entry, units, replacement)
            changes.append((sidecar, replacement))
        except (OSError, ValueError, RecursionError):
            failed.append(entry['title'])
    if failed:
        summarize_carry_read_failures(failed)
        raise CarryReadError(CARRY_READ_FAILED)
    for sidecar, raw in changes:
        if raw:
            write_raw(sidecar, raw)
        else:
            sidecar.unlink(missing_ok=True)
    if manifest != strict_json(manifest_raw):
        save(manifest_path, manifest)


def summarize_carry_read_failures(titles):
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary and titles:
        names = ', '.join(' '.join(title.split()) for title in titles[:20])
        with open(summary, 'a', encoding='utf-8') as fh:
            fh.write(f'- 보존 읽기 실패 {len(titles)}건 ({names})\n')


def discard(file, entry):
    file.unlink(missing_ok=True)
    for key in ('sha256', 'collected_at', 'raw_status', 'fetch', 'dropped_addenda'):
        entry.pop(key, None)


def collect_entry(client, out, entry, old, date):
    entry = dict(entry)
    phase = CARRY_READ_FAILED
    replaced = False  # True once a fetch has started for a body whose old RAW is not reusable
    try:
        file = out / entry['path']
        sidecar = carry_path(file, entry['id'])
        carried, carried_raw = read_carry(sidecar, entry)
        phase = 'RAW_CACHE_READ_FAILED'
        raw = file.read_bytes() if file.exists() else b''
        reuse = (not old.get('force_fetch') and old.get('path') == entry['path'] and reusable(old, entry['row']) and
                 (old.get('status') == 'SUCCESS' or old.get('reason') == 'DETAIL_VALIDATION_FAILED'
                  or old.get('raw_status') in {'SUCCESS', 'DETAIL_VALIDATION_FAILED'}) and
                 old.get('sha256') == hashlib.sha256(raw).hexdigest())
        if not reuse:
            for key in ('detail_source', 'fallback_reason', 'dropped_addenda'):
                entry.pop(key, None)
            phase = 'DETAIL_FETCH_FAILED'
            replaced = (old.get('force_fetch') or old.get('path') != entry['path']
                        or not reusable(old, entry['row']))
            # One request per document. The eflaw answer is already the fallback the old
            # target=law path used for repeal-only bodies, so no second request is made.
            _, fresh = client.get('lawService.do', fetch_params(entry), original=True)
            if credential_markers(fresh):
                raise ValueError('CREDENTIAL_BEARING_ORIGINAL_NOT_PERSISTED')
            bind_current(fresh, entry)  # a mismatched body is never written
            # Never derive carried addenda from a body that failed the publication gate.
            old_raw = b'' if old.get('force_fetch') else raw
            if old_raw:
                dropped = dropped_addenda(old_raw, fresh, entry['id'])
                if dropped is not None:
                    entry['dropped_addenda'] = dropped
            phase = 'DETAIL_VALIDATION_FAILED'
            validation_error = None
            try:
                _, count, warnings = validate_raw(fresh, entry['row'], date, with_warnings=True, fetch=FETCH)
            except Exception as exc:
                validation_error = exc
            # Keep existing carry on validation failure, and save newly missing units
            # before replacing their only copy in the old RAW.
            phase = 'ADDENDA_CARRY_WRITE_FAILED'
            older = prior_addenda(old_raw, entry['id'])
            newer = prior_addenda(fresh, entry['id'])
            collected_at = None
            if older:
                collected_at = raw_collected_at(file, raw, old)
            units = merge_carry(carried, older, newer, date, collected_at, prune=False)
            final_units = (merge_carry(carried, older, newer, date, collected_at)
                           if carried and validation_error is None else units)
            phase = 'RAW_WRITE_FAILED'
            file.parent.mkdir(parents=True, exist_ok=True)
            tmp = file.with_suffix('.tmp')
            try:
                tmp.write_bytes(fresh)
                phase = 'ADDENDA_CARRY_WRITE_FAILED'
                carried_raw = persist_carry(sidecar, entry, carried_raw, units)
                phase = 'RAW_WRITE_FAILED'
                tmp.replace(file)
            finally:
                tmp.unlink(missing_ok=True)
            if final_units != units:
                phase = 'ADDENDA_CARRY_WRITE_FAILED'
                persist_carry(sidecar, entry, carried_raw, final_units)
            raw = fresh
        else:
            bind_current(raw, entry)
            entry.update({k: old[k] for k in ('dropped_addenda',) if k in old})
        entry.update(sha256=hashlib.sha256(raw).hexdigest(), fetch=FETCH,
                     collected_at=old.get('collected_at', stamp()) if reuse else stamp(), reused=reuse)
        phase = 'DETAIL_VALIDATION_FAILED'
        if reuse:
            _, count, warnings = validate_raw(raw, entry['row'], date, with_warnings=True, fetch=FETCH)
        elif validation_error is not None:
            raise validation_error
        entry.update(status='SUCCESS', raw_status='SUCCESS', articles=count, warnings=warnings)
    except EditionMismatch as exc:
        # Not the current edition: keep no body (nor a stale one) for this document.
        discard(file, entry)
        entry.update(reused=reuse, status='FAILED', reason='CURRENT_EDITION_MISMATCH',
                     detail=safe_detail(exc, getattr(client, 'credential', '')))
    except DailyLedgerError:
        raise
    except Exception as exc:
        reason = budget_reason(exc)
        if phase == CARRY_READ_FAILED and old.get('path') == entry['path']:
            # Keep the old RAW receipt usable for explicit offline recovery.
            entry = dict(old)
            entry.pop('reused', None)
            if old['status'] == 'SUCCESS':
                entry['raw_status'] = 'SUCCESS'
        if replaced and phase == 'DETAIL_FETCH_FAILED' and reason not in BUDGET_REASONS:
            # The old RAW came from another fetch or is too old to stand in; the release zips
            # this folder, so it must not stay next to a FAILED entry as if it were current.
            discard(file, entry)
        if phase == 'DETAIL_VALIDATION_FAILED':
            entry['raw_status'] = 'DETAIL_VALIDATION_FAILED'
        entry.update(status='FAILED', reason=reason or phase,
                     detail=safe_detail(exc, getattr(client, 'credential', '')))
    return entry


def copy_prior_raw(source, target, entry):
    try:
        raw = source.read_bytes()
    except FileNotFoundError:
        return
    if credential_markers(raw):
        raise ValueError('CREDENTIAL_BEARING_ORIGINAL_NOT_PERSISTED')
    collected_at = datetime.fromisoformat(raw_collected_at(source, raw, entry))
    write_raw(target, raw, mtime=int(collected_at.timestamp() * 1_000_000_000))


def relocate_cache(out, manifest_path, previous, documents, cached):
    """Copy renamed documents before publishing a checkpoint with their new paths."""
    moves, failed = [], {}
    for entry in documents:
        lid = entry['id']
        old = cached.get(lid, {})
        if not old.get('path') or old['path'] == entry['path']:
            continue
        source, target = out / old['path'], out / entry['path']
        old_sidecar, new_sidecar = carry_path(source, lid), carry_path(target, lid)
        try:
            _, raw = read_carry(old_sidecar, old)
            # An interrupted relocation may have left an exact copy at the destination.
            if new_sidecar.exists() and read_carry(new_sidecar, old)[1] != raw:
                raise CarryReadError('ADDENDA_CARRY_LOCATION_MISMATCH')
        except (OSError, ValueError, RecursionError) as exc:
            failed[lid] = exc
        else:
            moves.append((old, source, target, old_sidecar, new_sidecar, raw))
    if failed:
        return [], failed

    # A rename can take over another law's path. Checkpoint those originals at
    # distinct paths before any destination write could overwrite them.
    destinations = {target for _, _, target, _, _, _ in moves}
    staged = {}
    for old in cached.values():
        source = out / old['path']
        if source not in destinations:
            continue
        lid = old['id']
        backup = source.with_suffix(f'.{lid}.prior.json')
        copy_prior_raw(source, backup, old)
        _, raw = read_carry(carry_path(source, lid), old)
        if raw:
            write_raw(carry_path(backup, lid), raw)
        staged[lid] = backup
    if staged:
        save(manifest_path, {**previous, 'status': 'INCOMPLETE', 'documents': [
            dict(old, path=str(staged[old['id']].relative_to(out))) if old['id'] in staged else old
            for old in previous['documents']]})

    active_paths = {out / entry['path'] for entry in documents}
    cleanup = []
    for old, source, target, old_sidecar, new_sidecar, raw in moves:
        copy_prior_raw(staged.get(old['id'], source), target, old)
        if raw:
            write_raw(new_sidecar, raw)
            cleanup.append(old_sidecar)
        if source not in active_paths:
            cleanup.append(source)
    for lid, backup in staged.items():
        cleanup.extend((backup, carry_path(backup, lid)))
    return cleanup, failed


def collect(client, out, date, *, outcome=None):
    outcome = outcome if outcome is not None else {}
    outcome['budget_only'] = False
    start = time.monotonic()
    manifest_path = out / 'manifest.json'
    previous = strict_json(manifest_path.read_bytes()) if manifest_path.exists() else {}
    cached = {r['id']: r for r in previous.get('documents', [])}
    for lid in repair_ids(out):
        if lid in cached:
            cached[lid] = dict(cached[lid], force_fetch=True)
    manifest = {'schema': 2, 'date': date, 'started_at': stamp(), 'status': 'INCOMPLETE',
                'list_count': 0, 'api_calls': 0, 'documents': []}
    try:
        daily = getattr(client, 'daily', None)
        if daily:
            count = previous.get('list_count')
            pages = (count + 99) // 100 if type(count) is int and count > 0 else 60
            daily.reserve(pages)
        progress = {}
        rows, total = catalog(client, date, progress)
        manifest['law_kinds_rejected'] = progress.get('law_kinds_rejected', {})
        report_progress(progress)
        groups = grouping(rows)
        manifest['list_count'] = total
        for row in rows:
            lid = text(row, '법령ID')
            group, kind, path = groups[lid]
            manifest['documents'].append({'id': lid, 'mst': text(row, '법령일련번호'),
                'title': text(row, '법령명한글', '법령명_한글'), 'group': group,
                'kind': kind, 'path': path, 'effective': text(row, '시행일자'),
                'published': text(row, '공포일자'), 'row': row, 'status': 'PENDING'})
            old = cached.get(lid, {})
            entry = manifest['documents'][-1]
            entry.update({k: old[k] for k in CARRY_FIELDS if k in old})
            state = old.get('raw_status') or (old.get('reason') if old.get('status') == 'FAILED' else old.get('status'))
            if old.get('path') == path and reusable(old, row) and state in {'SUCCESS', 'DETAIL_VALIDATION_FAILED'}:
                # Preserve known RAW receipts even if this run stops before replaying this entry.
                manifest['documents'][-1].update({k: old[k] for k in ('sha256', 'collected_at', 'fetch', 'dropped_addenda') if k in old})
                manifest['documents'][-1]['raw_status'] = state
        cleanup, move_failures = relocate_cache(out, manifest_path, previous, manifest['documents'], cached)
        if move_failures:
            for index, entry in enumerate(manifest['documents']):
                lid = entry['id']
                if lid in cached:
                    entry = dict(cached[lid])
                    if entry['status'] == 'SUCCESS':
                        entry['raw_status'] = 'SUCCESS'
                if lid in move_failures:
                    entry.update(status='FAILED', reason=CARRY_READ_FAILED,
                                 detail=safe_detail(move_failures[lid], getattr(client, 'credential', '')))
                manifest['documents'][index] = entry
    except DailyLedgerError:
        raise
    except Exception as exc:
        outcome['budget_only'] = budget_reason(exc) is not None
        outcome.update(exit_reason='PARTIAL_BUDGET' if outcome['budget_only'] else 'CATALOG_FAILED',
                       counts=None)
        save(out / 'attempt.json', {'status': 'FAILED', 'reason': 'CATALOG_FAILED',
             'detail': safe_detail(exc, getattr(client, 'credential', '')), 'api_calls': client.calls,
             'started_at': manifest['started_at']})
        return False
    save(manifest_path, manifest)
    for path in cleanup:
        path.unlink(missing_ok=True)
    checkpoint_seconds = 0
    processed = 0
    last_checkpoint = time.monotonic()
    checkpoint_count = 0
    with ThreadPoolExecutor(max_workers=3) as pool:
        remaining = iter(enumerate(manifest['documents'] if not move_failures else []))
        active = {}
        budget_exhausted = False
        while True:
            while not budget_exhausted and len(active) < 3:
                pair = next(remaining, None)
                if pair is None:
                    break
                index, entry = pair
                active[pool.submit(collect_entry, client, out, entry, cached.get(entry['id'], {}), date)] = index
            if not active:
                break
            done, _ = wait(active, return_when=FIRST_COMPLETED)
            for future in done:
                index = active.pop(future)
                result = future.result()
                manifest['documents'][index] = result
                processed += 1
                budget_exhausted |= result.get('reason') in BUDGET_REASONS
            manifest.update(api_calls=client.calls, elapsed_seconds=round(time.monotonic()-start, 2))
            if processed - checkpoint_count >= 25 or time.monotonic() - last_checkpoint >= 5 or budget_exhausted:
                checkpoint_start = time.monotonic()
                save(manifest_path, manifest)
                checkpoint_seconds += time.monotonic() - checkpoint_start
                last_checkpoint, checkpoint_count = time.monotonic(), processed
    documents = manifest['documents']
    reason, counts = partial_collection_outcome(documents, LAW_DOCUMENT_FAILURES)
    complete = collection_complete(documents)
    outcome.update(budget_only=reason == 'PARTIAL_BUDGET', counts=counts,
                   exit_reason='COMPLETE' if complete else reason)
    manifest['status'] = 'COMPLETE' if complete else 'INCOMPLETE'
    manifest.update(completed_at=stamp(), api_calls=client.calls,
                    elapsed_seconds=round(time.monotonic()-start, 2), processed_documents=processed,
                    reused_documents=sum(e.get('reused') is True for e in documents),
                    fetched_documents=sum(e.get('reused') is False for e in documents),
                    status_counts=dict(Counter(e['status'] for e in documents)),
                    failure_distribution=failure_distribution(documents),
                    checkpoint_seconds=round(checkpoint_seconds, 3),
                    performance=client.metrics() if hasattr(client, 'metrics') else {})
    save(manifest_path, manifest)
    save(out / 'collection-failures.json', failure_report(documents))
    summarize_carry_read_failures([entry['title'] for entry in documents
                                   if entry.get('reason') == CARRY_READ_FAILED])
    # Numeric aggregate only; no URLs, credentials or transport exception strings.
    print(json.dumps({'collection_performance': manifest['performance'],
                      'processed_documents': processed, 'status_counts': manifest['status_counts'],
                      'reused_documents': manifest['reused_documents'],
                      'fetched_documents': manifest['fetched_documents'],
                      'checkpoint_seconds': manifest['checkpoint_seconds']}, ensure_ascii=False))
    return manifest['status'] == 'COMPLETE'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', type=Path, default=Path('auto/official-all'))
    ap.add_argument('--partial-ok', action='store_true',
                    help='exit 0 when the run stopped only at a collection budget; next run resumes')
    ap.add_argument('--record-publication-failure', action='store_true')
    ap.add_argument('--check-resume', action='store_true',
                    help='check the cached manifest without accessing the API or its credential')
    ap.add_argument('--scheduled', action='store_true',
                    help='allow a new weekly collection on Monday only')
    ap.add_argument('--backfill-carry', type=Path, metavar='OLD_COLLECTION',
                    help='carry missing addenda from an older collection without API requests')
    args = ap.parse_args()
    if args.backfill_carry is not None:
        try:
            backfill_carry(args.out, args.backfill_carry)
        except CarryReadError:
            print(CARRY_READ_FAILED)
            return 1
        except (OSError, ValueError, KeyError, TypeError):
            print('ADDENDA_CARRY_BACKFILL_FAILED')
            return 1
        return 0
    if args.record_publication_failure:
        raw = (args.out / 'manifest.json').read_bytes()
        save(args.out / FAILURE_RECEIPT, {'manifest': hashlib.sha256(raw).hexdigest(),
                                         'ids': failed_bodies(args.out, strict_json(raw))})
        return 0
    if args.check_resume:
        manifest_path = args.out / 'manifest.json'
        manifest = strict_json(manifest_path.read_bytes()) if manifest_path.exists() else {}
        current = now()
        attempt_path = args.out / 'attempt.json'
        attempt = strict_json(attempt_path.read_bytes()) if args.scheduled and attempt_path.exists() else {}
        if resume_not_needed(manifest, current) and not repair_ids(args.out):
            if args.scheduled:
                # The workflow already checked for a published Release. Reuse this
                # checkpoint to retry publication without starting another collection.
                write_outputs(publish_only='true')
                return 0
            write_outputs(skip='true')
            summary = os.environ.get('GITHUB_STEP_SUMMARY')
            if summary:
                with open(summary, 'a', encoding='utf-8') as fh:
                    fh.write('이어받을 것 없음\n')
        elif args.scheduled:
            continuing = any(started_this_week(state, current) for state in (manifest, attempt))
            if scheduled_day_changed(current.date()) or (current.weekday() != 0 and not continuing):
                write_outputs(skip='true')
                summary = os.environ.get('GITHUB_STEP_SUMMARY')
                if summary:
                    with open(summary, 'a', encoding='utf-8') as fh:
                        fh.write('이번 KST 주에 이어받을 법령 수집 없음\n')
        return 0
    try:
        limit = daily_limit(os.environ.get('LAW_ALL_DAILY_CALLS'))
    except ValueError as exc:
        print(safe_reason(str(exc)))
        report_collection_exit('COLLECTION_EXIT', False, 'LEDGER_FAILED')
        return 1
    token = os.environ.pop('LAW_ALL_GITHUB_LEDGER_TOKEN', '')
    remote = GitHubDailyCalls(os.environ['GITHUB_REPOSITORY'], os.environ['GITHUB_SHA'], token) if token else None
    daily = DailyCalls(args.out, limit, remote)
    credential = os.environ.get('LAW_OC', '')
    if not credential:
        print('LAW_OC_NOT_AVAILABLE')
        report_collection_exit('COLLECTION_EXIT', False, 'CREDENTIAL_MISSING')
        return 1
    outcome = {}
    try:
        ok = collect(Client(credential, daily=daily), args.out, today(), outcome=outcome)
        if remote:
            remote.settle()
        used = daily.report()
    except DailyLedgerError as exc:
        print(safe_reason(str(exc)))
        report_collection_exit('COLLECTION_EXIT', False, 'LEDGER_FAILED')
        return 1
    write_outputs(daily_calls=used, daily_limit=daily.effective_limit(daily.stopped_day if daily.stopped else now().date()),
                  daily_cap_stop=int(daily.stopped))
    print('COLLECTION_COMPLETE' if ok else 'COLLECTION_INCOMPLETE')
    report_collection_exit('COLLECTION_EXIT', ok, outcome['exit_reason'], outcome.get('counts'))
    # Only this invocation's budget outcome qualifies; old manifests cannot hide list failures.
    return 0 if ok or (args.partial_ok and outcome.get('budget_only')) else 1


def report_progress(values):
    if summary := os.environ.get('GITHUB_STEP_SUMMARY'):
        line = ' '.join(f'{key}={json.dumps(value, ensure_ascii=False, sort_keys=True)}'
                        for key, value in values.items())
        with open(summary, 'a', encoding='utf-8') as stream:
            stream.write(f'\n`{line}`\n')


def collection_exit_line(label, reason, counts=None):
    line = f'{label} {reason}'
    if counts is not None:
        line += ' document_failures={document_failures} limit={limit} pending={pending}'.format(**counts)
    return line


def report_collection_exit(label, complete, reason, counts=None):
    print(collection_exit_line(label, reason, counts))
    write_outputs(exit_reason=reason)
    write_step_output(complete)


def write_step_output(complete):
    """Expose completion to later workflow steps; build/publish/deploy run only when complete."""
    write_outputs(complete='true' if complete else 'false')


def write_outputs(**values):
    target = os.environ.get('GITHUB_OUTPUT')
    if target:
        with open(target, 'a', encoding='utf-8') as fh:
            for key, value in values.items():
                fh.write(f'{key}={value}\n')


if __name__ == '__main__':
    raise SystemExit(main())
