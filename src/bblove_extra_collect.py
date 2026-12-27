"""Resumable collection of treaties, interpretations and Constitutional Court decisions."""
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
import hashlib
from html import unescape
import json
import os
import re
from string import punctuation
import time
from unicodedata import category, name

from bblove_committee_release import gate
from bblove_law_all import Client, budget_reason, now, save, write_raw
from bblove_precedent_collect import save_manifest
from bblove_storage import strict_json


PAGE_SIZE = 100
EXTRA_DAILY_LIMITS = (2000, 2000, 2000, 3000, 3000, 3000, 3000)
REQUEST_INTERVAL_SECONDS = 1
# 3,000 calls × 1 s + 2,400 s for slow responses, retries and the last request's deadline reserve.
COLLECTION_SECONDS = 5400
DATE_SHAPE_LIMIT = 20
EXTRA_DIAGNOSTIC_DEFAULTS = {
    'list_date_invalid': 0,
    'list_date_shapes': {},
    'list_row_invalid': 0,
    'list_serial_invalid': 0,
    'detail_date_missing': 0,
}


DETAIL_STATE_FILE = 'detail-retries.json'
OUTAGE_DAYS_FILE = 'detail-outage-days.json'
DETAIL_FAILURE_LIMIT = 10
RETRYABLE_DETAIL_CODES = frozenset({'REQUEST_FAILED_AFTER_RETRIES', 'EXTRA_OBJECT_MISSING'})
DETAIL_FAILURE_CODES = RETRYABLE_DETAIL_CODES | {
    'EXTRA_DETAIL_IDENTITY', 'EXTRA_DETAIL_FIELDS_MISSING', 'EXTRA_DETAIL_FIELDS_EMPTY',
    'EXTRA_SERIAL_INVALID', 'NESTING_LIMIT', 'EXTRA_DETAIL_OTHER',
}
LEGACY_FAILURE_REASON = '(사유 기록 전)'


def collection_day():
    day = os.environ.get('COLLECT_KST_DAY')
    return date.fromisoformat(day) if day else now().date()


def canonical_day(value):
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError('EXTRA_CHECKPOINT_INVALID')
    return value


def detail_failure_reason(exc):
    if isinstance(exc, RecursionError):
        return 'NESTING_LIMIT'
    if len(exc.args) == 1 and type(exc.args[0]) is str and exc.args[0] in DETAIL_FAILURE_CODES:
        return exc.args[0]
    return 'EXTRA_DETAIL_OTHER'


@dataclass
class DetailRun:
    responses: int = 0
    empty_count: int = 0
    results: Counter = field(default_factory=Counter)
    interrupted: dict = field(default_factory=dict)
    failures: dict = field(default_factory=dict)
    stopped: set = field(default_factory=set)

    def finish(self, out, day):
        if not self.responses:
            for cp, entries in self.interrupted.items():
                for sid, previous in entries.items():
                    cp.failed_reasons[sid] = 'EXTRA_DETAIL_FIELDS_EMPTY'
                    cp.pending_review[sid] = True
                    cp.restore_checked(sid, previous)
                cp.save_detail_state()
        path = out / OUTAGE_DAYS_FILE
        if self.responses:
            path.unlink(missing_ok=True)
        elif self.failures:
            # This history is shared by the two targets and only lives in the cache.
            days = strict_json(path.read_bytes()) if path.exists() else []
            if not isinstance(days, list):
                raise ValueError('EXTRA_CHECKPOINT_INVALID')
            days = sorted({day.isoformat(), *(canonical_day(value) for value in days)})[-3:]
            save(path, days)
            if len(days) < 3:
                return
        for checkpoint, failures in self.failures.items():
            checkpoint.count_retries(failures, day)


class ExtraClient(Client):
    """Serial extra collection using the shared transport, retries and ledger."""

    def __init__(self, credential, seconds=COLLECTION_SECONDS, **kwargs):
        # Use the extra deadline while keeping the shared client's admission checks.
        super().__init__(credential, seconds=0, interval=REQUEST_INTERVAL_SECONDS, **kwargs)
        self.deadline += min(seconds, COLLECTION_SECONDS)

    def get(self, endpoint, params, *, original=False, attempts=4):
        self.local.attempt = 0
        return super().get(endpoint, params, original=original, attempts=attempts)

    def _admit(self):
        if self.local.attempt:
            # The shared client also keeps its own 1/2/4 s backoff and HTTP cooldown.
            retry_delay = REQUEST_INTERVAL_SECONDS * 2 ** self.local.attempt
            self.cooldown_until = max(self.cooldown_until, self.local.transport_end + retry_delay)
        super()._admit()
        self.local.attempt += 1
        self.local.transport_end = self.local.last

    def _transport(self, request, timeout):
        self.local.last = time.monotonic()
        try:
            return super()._transport(request, timeout)
        finally:
            self.local.transport_end = time.monotonic()


@dataclass(frozen=True)
class Schema:
    list_root: str
    rows: str
    detail_root: str
    serial: str
    list_date: str
    detail_date: str
    number: str
    title: str
    body: tuple[str, ...]
    sort: str


SCHEMAS = {
    'expc': Schema('Expc', 'expc', 'ExpcService', '법령해석례일련번호', '회신일자', '해석일자',
                   '안건번호', '안건명', ('질의요지', '회답', '이유'), 'ddes'),
    'detc': Schema('DetcSearch', 'Detc', 'DetcService', '헌재결정례일련번호', '종국일자', '종국일자',
                   '사건번호', '사건명', ('판시사항', '결정요지', '전문'), 'efdes'),
}


TARGETS = ('trty', *SCHEMAS)


def extra_daily_ceiling(day):
    return EXTRA_DAILY_LIMITS[day.weekday()]


def serial(value):
    if type(value) not in (int, str) or not re.fullmatch(r'[0-9]{1,12}', str(value)):
        raise ValueError('EXTRA_SERIAL_INVALID')
    return str(value)


def numeric_count(value):
    if type(value) not in (int, str) or not re.fullmatch(r'[0-9]{1,10}', str(value)):
        raise ValueError('EXTRA_TOTAL_INVALID')
    return int(value)


def iso_date(value):
    value = value.strip(' ') if isinstance(value, str) else ''
    if match := re.fullmatch(r'([0-9]{4})([./-]) ?([0-9]{1,2})\2 ?([0-9]{1,2})(\.?)', value):
        if match[5] and match[2] != '.':
            raise ValueError('EXTRA_DATE_INVALID')
        value = match[1] + match[3].zfill(2) + match[4].zfill(2)
    if not re.fullmatch('[0-9]{8}', value):
        raise ValueError('EXTRA_DATE_INVALID')
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise ValueError('EXTRA_DATE_INVALID') from None


def optional_date(value):
    try:
        return iso_date(value)
    except ValueError:
        return None


def date_shape_char(char):
    if char.isnumeric():
        return '9'
    if char.isspace():
        return '_'
    char_name = name(char, '')
    if char_name.startswith('HANGUL'):
        return '가'
    if char.isalpha() and 'LATIN' in char_name:
        return 'a'
    return char if char in punctuation or category(char).startswith('P') else '?'


DATE_SHAPE_LABELS = ('(없음)', '(숫자형)', '(빈 값)', '(그 밖)')


def date_shape(value):
    if value is None:
        return '(없음)'
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return '(숫자형)'
    if not isinstance(value, str):
        return '?'
    if not value.strip():
        return '(빈 값)'
    return ''.join(map(date_shape_char, value[:20]))


def read_diagnostics(catalog):
    stats = {key: catalog.get(key, default) for key, default in EXTRA_DIAGNOSTIC_DEFAULTS.items()}
    shapes = stats['list_date_shapes']
    if (any(type(n) is not int or n < 0 for key, n in stats.items() if key != 'list_date_shapes')
            or not isinstance(shapes, dict)
            or len(shapes.keys() - {'(그 밖)'}) > DATE_SHAPE_LIMIT
            or any(type(count) is not int or count <= 0 or
                   (shape not in DATE_SHAPE_LABELS and
                    (not 1 <= len(shape) <= 20 or shape != date_shape(shape)))
                   for shape, count in shapes.items())
            or sum(shapes.values()) != stats['list_date_invalid']):
        raise ValueError('EXTRA_CHECKPOINT_INVALID')
    return dict(stats, list_date_shapes=dict(shapes))


def object_at(doc, key):
    value = doc.get(key)
    if not isinstance(value, dict):
        raise ValueError('EXTRA_OBJECT_MISSING')
    return value


def safe_number(value):
    if not isinstance(value, str) or not value.strip() or 'REDACTED' in value or contains_pii(value):
        return ''
    credential = os.environ.get('LAW_OC')
    if credential:
        from secret_scan import variants
        if any(token.lower() in value.encode().lower() for token in variants(credential)):
            return ''
    return value


def invalid_key(row, schema):
    # Titles and result positions can change between scans.
    identity = (row.get(schema.serial), row.get(schema.number))
    if any(str(value).strip() for value in identity if value is not None):
        row = identity
    return hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()


def list_page(doc, schema, stats, *, known=None, numbers=None, invalid=None):
    root = object_at(doc, schema.list_root)
    total = numeric_count(root.get('totalCnt'))
    rows = root.get(schema.rows, [])
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list):
        raise ValueError('EXTRA_LIST_ROWS_INVALID')
    entries = []
    for row in rows:
        row = row if isinstance(row, dict) else {}
        if known is not None:
            try:
                key_id = serial(row.get(schema.serial))
            except ValueError:
                if invalid is not None:
                    invalid[invalid_key(row, schema)] += 1
                stats['list_serial_invalid'] += 1
                continue
            if key_id in known:
                continue
            known.add(key_id)
        if any(not isinstance(row.get(key), str) or not row[key].strip()
               for key in (schema.number, schema.title)):
            stats['list_row_invalid'] += 1
        value = row.get(schema.list_date)
        day = optional_date(value)
        if day is None:
            stats['list_date_invalid'] += 1
            shapes = stats['list_date_shapes']
            shape = date_shape(value)
            if shape not in shapes and len(shapes.keys() - {'(그 밖)'}) >= DATE_SHAPE_LIMIT:
                shape = '(그 밖)'
            shapes[shape] = shapes.get(shape, 0) + 1
        try:
            sid = serial(row.get(schema.serial))
        except ValueError:
            if invalid is not None:
                invalid[invalid_key(row, schema)] += 1
            stats['list_serial_invalid'] += 1
            continue
        if numbers is not None:
            numbers[sid] = safe_number(row.get(schema.number))
        entries.append((sid, day))
    return total, len(rows), entries


def normalize(doc, target, sid):
    schema = SCHEMAS[target]
    body = object_at(doc, schema.detail_root)
    if serial(body.get(schema.serial)) != sid:
        raise ValueError('EXTRA_DETAIL_IDENTITY')
    if any(not isinstance(body.get(key), str)
           for key in (schema.title, schema.number, *schema.body)):
        raise ValueError('EXTRA_DETAIL_FIELDS_MISSING')
    if (not all(body[key].strip() for key in (schema.title, schema.number))
            or not any(body[key].strip() for key in schema.body)):
        raise ValueError('EXTRA_DETAIL_FIELDS_EMPTY')
    return {'id': sid, 'target': target, 'date': optional_date(body.get(schema.detail_date)),
            'number': body[schema.number], 'title': body[schema.title],
            'body': {key: body[key] for key in schema.body}}


def strings(node):
    if isinstance(node, dict):
        for key, value in node.items():
            yield key
            yield from strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from strings(value)
    elif isinstance(node, str) or type(node) is int:
        yield str(node)


def pii_rules(value):
    decoded = unescape(value)
    # Identical decoded and visible strings give the same set of matches.
    forms = dict.fromkeys((value, decoded, re.sub(r'<[^<>]*>', '', decoded)))
    return gate({str(i): form for i, form in enumerate(forms)})


def contains_pii(doc):
    # Scan all source strings, including keys and fields outside the normalized projection.
    return any(pii_rules(value) for value in strings(doc))


class Review:
    """Keep receipt dates separate from failure retries and publication counters."""

    def __init__(self, folder, day):
        self.path = folder / 'review.json'
        self.day = day.isoformat()
        self.state = strict_json(self.path.read_bytes()) if self.path.exists() else {}
        self.dates = self.state.setdefault('dates', {})
        if not isinstance(self.dates, dict):
            raise ValueError('EXTRA_CHECKPOINT_INVALID')
        for checked in self.dates.values():
            canonical_day(checked)
        if self.state.get('day') != self.day:
            self.state.pop('deferred', None)
            self.state.update(day=self.day, calls=0, changed=0, failures={}, streak=0)
        if any(type(self.state.get(key)) is not int or self.state[key] < 0
               for key in ('calls', 'changed', 'streak')):
            raise ValueError('EXTRA_CHECKPOINT_INVALID')
        self.cutoff = day.toordinal() - 28

    def due(self, key, fallback=None):
        checked = self.dates.get(key, fallback)
        return not checked or date.fromisoformat(checked).toordinal() <= self.cutoff

    def save(self):
        save_manifest(self.path, self.state)

    def check(self, client, key, path, params, fields, attempts):
        state = self.state
        state['calls'] += 1
        self.save()  # Reserve one attempt before I/O, shared across restarts.
        reason = None
        before = client.calls if attempts is not None else 0
        try:
            try:
                _, raw = client.get('lawService.do', params, original=True, attempts=1)
            finally:
                if attempts is not None:
                    attempts[params['target']]['detail'] += client.calls - before
            old = strict_json(path.read_bytes())
            doc = strict_json(raw)
            if contains_pii(doc):
                reason = 'PRIVACY'
            elif any(a.strip() and not b.strip() for a, b in zip(fields(old), fields(doc), strict=True)):
                reason = 'BODY_LOSS'
            elif doc != old:
                save(self.path.parent.parent / 'unpublished.json', True)
                write_raw(path, raw)
                state['changed'] += 1
        except (ValueError, RecursionError, OSError) as exc:
            if budget_reason(exc):
                state['calls'] -= 1
                self.save()
                return False
            reason = 'BODY_LOSS' if str(exc) == 'EXTRA_DETAIL_FIELDS_EMPTY' else 'REQUEST_OR_VALIDATION'
        # A partial treaty must remain due on the next collection day.
        if reason == 'BODY_LOSS' and params['target'] == 'trty':
            state.setdefault('deferred', []).append(key)
        else:
            self.dates[key] = self.day
        state['streak'] = state['streak'] + 1 if reason else 0
        if reason:
            failures = state['failures']
            failures[reason] = failures.get(reason, 0) + 1
        self.save()
        return True

    def report(self, target, remaining):
        state = self.state
        if dest := os.getenv('GITHUB_STEP_SUMMARY'):
            with open(dest, 'a', encoding='utf-8') as stream:
                print(target, 'review', state['calls'], 'changed', state['changed'],
                      'failures', state['failures'], 'remaining', remaining, file=stream)
                if state['calls'] >= 50 and state['changed'] * 5 > state['calls']:
                    print(target, 'REVIEW_HIGH_CHANGE', file=stream)
                if state['failures'].get('PRIVACY'):
                    print(target, 'REVIEW_PRIVACY', file=stream)


def review_queue(catalogs, day, *, schedule=False):
    reviews = {target: Review(cp.out, day) for target, cp in catalogs.items()}
    left = extra_daily_ceiling(day) // 5 - sum(r.state['calls'] for r in reviews.values())
    queue = []
    for target, cp in catalogs.items():
        review = reviews[target]
        for sid, listed in cp.ids.items():
            if not review.due(sid) or not cp.raw_path(sid).is_file():
                continue
            if schedule:
                if left > 0 and review.state['streak'] < 10:
                    return True
                break
            checked = review.dates.get(sid, '')
            blank = False
            if not checked:
                key = '전문' if target == 'detc' else '회답'
                raw = strict_json(cp.raw_path(sid).read_bytes())
                blank = not normalize(raw, target, sid)['body'][key].strip()
            queue.append((checked, not blank, -int((listed or '0').replace('-', '')), target, sid))
    if schedule:
        return False
    return reviews, left, sorted(queue)


def review_received(client, catalogs, day, attempts=None):
    reviews, left, queue = review_queue(catalogs, day)
    remaining = Counter(target for *_, target, sid in queue)
    for *_, target, sid in queue:
        if left <= 0:
            break
        review = reviews[target]
        if review.state['streak'] >= 10:
            continue
        params = {'target': target, 'ID': sid}
        if not review.check(client, sid, catalogs[target].raw_path(sid), params,
                            lambda doc: normalize(doc, target, sid)['body'].values(), attempts):
            break
        remaining[target] -= 1
        left -= 1
    for target, review in reviews.items():
        review.report(target, remaining[target])


class Checkpoint:
    def __init__(self, out, target):
        self.out = out / target
        self.target = target
        self.catalog_path = self.out / 'catalog.json'
        self.errors_path = self.out / 'outcomes.json'
        self.detail_state_path = self.out / DETAIL_STATE_FILE
        self.total, self.page, self.ids = None, 1, {}
        self.errors = {}
        catalog = {}
        if self.catalog_path.exists():
            catalog = strict_json(self.catalog_path.read_bytes())
            self.total, self.page, self.ids = (catalog[k] for k in ('total', 'page', 'ids'))
        self.front = catalog.get('front', 1)
        if type(self.front) is not int or self.front < 1:
            raise ValueError('EXTRA_CHECKPOINT_INVALID')
        self.numbers = catalog.get('numbers', {})
        self.backfill = catalog.get('backfill', int(bool(self.ids)))
        if (not isinstance(self.numbers, dict) or self.numbers.keys() - self.ids.keys()
                or any(not isinstance(value, str) for value in self.numbers.values())
                or type(self.backfill) is not int or self.backfill < 0):
            raise ValueError('EXTRA_CHECKPOINT_INVALID')
        self.stats = read_diagnostics(catalog)
        invalid = catalog.get('invalid_rows', {})
        if (not isinstance(invalid, dict)
                or any(not re.fullmatch('[a-f0-9]{64}', key) or type(n) is not int or n < 1
                       for key, n in invalid.items())
                or sum(invalid.values()) > self.stats['list_serial_invalid']):
            raise ValueError('EXTRA_CHECKPOINT_INVALID')
        self.invalid_rows = Counter(invalid)
        self.refresh = dict(catalog_checked=None, catalog_new_ids=0, catalog_observed_total=None)
        self.scan_day, self.pages, self.cursor = None, 0, 1
        if 'refresh' in catalog:
            state = catalog['refresh']
            if not isinstance(state, dict) or not {'day', 'pages', 'cursor', *self.refresh} <= state.keys():
                raise ValueError('EXTRA_CHECKPOINT_INVALID')
            self.scan_day = canonical_day(state['day'])
            self.pages, self.cursor = state['pages'], state['cursor']
            self.refresh = {k: state[k] for k in self.refresh}
            if self.refresh['catalog_checked'] is not None:
                canonical_day(self.refresh['catalog_checked'])
            if (type(self.pages) is not int or not 0 <= self.pages <= 5
                    or type(self.cursor) is not int or self.cursor < 1):
                raise ValueError('EXTRA_CHECKPOINT_INVALID')
            self.refresh['catalog_new_ids'] = numeric_count(self.refresh['catalog_new_ids'])
            if self.refresh['catalog_observed_total'] is not None:
                numeric_count(self.refresh['catalog_observed_total'])
        if self.total is not None:
            if (self.total != numeric_count(self.total) or self.catalog_rows > self.total
                    or self.page != 1 + (self.catalog_rows + PAGE_SIZE - 1) // PAGE_SIZE):
                raise ValueError('EXTRA_CHECKPOINT_INVALID')
            for sid, day in self.ids.items():
                serial(sid)
                if day is not None:
                    date.fromisoformat(day)
        elif catalog:
            raise ValueError('EXTRA_CHECKPOINT_INVALID')
        if self.errors_path.exists():
            self.errors = strict_json(self.errors_path.read_bytes())
            if (not self.listed or self.errors.keys() - self.ids.keys()
                    or any(value not in ('FAILED', 'EXCLUDED') for value in self.errors.values())):
                raise ValueError('EXTRA_CHECKPOINT_OUTCOMES_INVALID')
        self.pending_review = {}
        self.checked, self.empty_attempts = {}, {}
        self.retries, self.failed_reasons = self.read_detail_state()
        # Recover an interrupted recheck after the atomic raw write.
        for sid in list(self.checked):
            if self.errors.get(sid) == 'FAILED' and self.raw_path(sid).is_file():
                del self.errors[sid]
                self.failed_reasons.pop(sid, None)
                self.pending_review.pop(sid, None)
                del self.checked[sid]
                save(self.errors_path, self.errors)
                self.save_detail_state()
        self.pending_detail = catalog.get('pending_detail_date_missing')
        if 'pending_detail_date_missing' in catalog:
            pending = self.pending_detail
            if not isinstance(pending, str) or not self.listed or pending not in self.ids:
                raise ValueError('EXTRA_CHECKPOINT_INVALID')
            if pending in self.errors:
                self.pending_detail = None
            else:
                self.stats['detail_date_missing'] += self.raw_path(pending).is_file()

    @property
    def catalog_rows(self):
        return len(self.ids) + self.stats['list_serial_invalid']

    @property
    def listed(self):
        return self.total is not None and self.catalog_rows == self.total

    def save_catalog(self, **pending):
        if self.scan_day:
            pending['refresh'] = dict(self.refresh, day=self.scan_day, pages=self.pages, cursor=self.cursor)
        if self.invalid_rows:
            pending['invalid_rows'] = dict(self.invalid_rows)
        save_manifest(self.catalog_path, {'front': self.front, 'total': self.total, 'page': self.page, 'ids': self.ids,
                                          'numbers': self.numbers, 'backfill': self.backfill,
                                          **self.stats, **pending})
        self.pending_detail = pending.get('pending_detail_date_missing')

    def raw_path(self, sid):
        return self.out / 'raw' / f'{sid}.json'

    def read_detail_state(self):
        if not self.detail_state_path.exists():
            return {}, {}
        try:
            state = strict_json(self.detail_state_path.read_bytes())
            allowed = {'retries', 'failed_reasons', 'checked', 'empty_attempts'}
            if self.target == 'detc':
                allowed.add('pending_review')
            if (not isinstance(state, dict) or not {'retries', 'failed_reasons'} <= state.keys()
                    or state.keys() - allowed
                    or any(not isinstance(entries, dict) or entries.keys() - self.ids.keys()
                           for entries in state.values())):
                raise ValueError('EXTRA_CHECKPOINT_INVALID')
            retries = {}
            for sid, entry in state['retries'].items():
                # An interruption between the raw/outcome write and cleanup can leave a stale retry.
                if sid in self.errors or self.raw_path(sid).is_file():
                    continue
                if (not isinstance(entry, dict) or entry.keys() != {'count', 'code', 'day'}
                        or type(entry['count']) is not int or entry['count'] not in (1, 2)
                        or not isinstance(entry['code'], str) or entry['code'] not in RETRYABLE_DETAIL_CODES):
                    raise ValueError('EXTRA_CHECKPOINT_INVALID')
                canonical_day(entry['day'])
                retries[sid] = entry
            reasons = {sid: code for sid, code in state['failed_reasons'].items()
                       if self.errors.get(sid) == 'FAILED'}
            if any(not isinstance(code, str) or code not in DETAIL_FAILURE_CODES for code in reasons.values()):
                raise ValueError('EXTRA_CHECKPOINT_INVALID')
            self.checked = {sid: canonical_day(day) for sid, day in state.get('checked', {}).items()
                            if sid in reasons}
            self.empty_attempts = {sid: canonical_day(day) for sid, day in state.get('empty_attempts', {}).items()}
            if self.target == 'detc':
                legacy = {sid: True for sid, code in reasons.items() if code == 'EXTRA_DETAIL_FIELDS_EMPTY'}
                self.pending_review = state.get('pending_review', legacy)
                if self.pending_review.keys() - legacy.keys() or any(
                        flag is not True for flag in self.pending_review.values()):
                    raise ValueError('EXTRA_CHECKPOINT_INVALID')
            return retries, reasons
        except (ValueError, RecursionError):
            raise ValueError('EXTRA_CHECKPOINT_INVALID') from None

    def detail_state(self):
        state = dict(retries=self.retries, failed_reasons=self.failed_reasons,
                     checked=self.checked, empty_attempts=self.empty_attempts)
        if self.target == 'detc':
            state['pending_review'] = self.pending_review
        return state

    def restore_checked(self, sid, previous):
        if previous is None:
            self.checked.pop(sid)
        else:
            self.checked[sid] = previous

    def save_detail_state(self):
        save(self.detail_state_path, self.detail_state())

    def save_outcomes(self, outcomes):
        self.errors.update(outcomes)
        save(self.errors_path, self.errors)
        if self.pending_detail in outcomes:
            self.save_catalog()

    def record(self, sid, status, reason=None):
        if reason is not None:
            self.failed_reasons[sid] = reason
            self.save_detail_state()
        self.save_outcomes({sid: status})
        self.clear_retry(sid)

    def clear_retry(self, sid):
        if self.retries.pop(sid, None) is not None:
            self.save_detail_state()

    def count_retries(self, failures, day):
        day = day.isoformat()
        exhausted = {}
        for sid, code in failures.items():
            previous = self.retries.get(sid, {})
            if previous.get('day') == day:
                continue
            count = previous.get('count', 0) + 1
            if count == 3:
                self.failed_reasons[sid] = code
                self.checked[sid] = day
                exhausted[sid] = 'FAILED'
            else:
                self.retries[sid] = {'count': count, 'code': code, 'day': day}
        # Commit reasons first and keep the previous count until the outcome is durable.
        self.save_detail_state()
        if exhausted:
            self.save_outcomes(exhausted)
            for sid in exhausted:
                del self.retries[sid]
            self.save_detail_state()

    def read(self, sid):
        path = self.raw_path(sid)
        if path.is_symlink() or sid in self.errors:
            raise ValueError('EXTRA_CHECKPOINT_RAW_INVALID')
        raw = path.read_bytes()
        doc = strict_json(raw)
        normalized = normalize(doc, self.target, sid)
        if contains_pii(doc):
            raise ValueError('EXTRA_CHECKPOINT_PRIVACY')
        return raw, normalized

    def fetch_catalog(self, client):
        schema = SCHEMAS[self.target]
        while not self.listed:
            doc, _ = client.get('lawSearch.do', {'target': self.target, 'sort': schema.sort,
                                                'page': self.page, 'display': PAGE_SIZE})
            stats = dict(self.stats, list_date_shapes=dict(self.stats['list_date_shapes']))
            total, row_count, entries = list_page(doc, schema, stats, numbers=self.numbers,
                                                  invalid=self.invalid_rows)
            expected = min(PAGE_SIZE, total - self.catalog_rows)
            new = dict(entries)
            if ((self.total is not None and self.total != total) or row_count != expected
                    or len(new) != len(entries) or new.keys() & self.ids.keys()):
                # Offset pagination may drift between runs. Rebuild the incomplete catalog next time.
                self.catalog_path.unlink(missing_ok=True)
                raise ValueError('EXTRA_CATALOG_TOTAL_MISMATCH')
            self.total = total
            self.ids.update(new)
            self.stats = stats
            if row_count:
                self.page += 1
            self.save_catalog()

    def refresh_catalog(self, client, day):
        today = day.isoformat()
        if not self.listed:
            return
        if self.scan_day != today:
            self.scan_day, self.pages = today, 0
            self.refresh['catalog_new_ids'] = 0
        schema = SCHEMAS[self.target]
        while True:
            deep = self.refresh['catalog_checked'] == today
            if deep:
                if self.pages >= 5:
                    return
                number = max(2, self.cursor)
                if (number - 1) * PAGE_SIZE >= (self.refresh['catalog_observed_total'] or 0):
                    self.cursor, self.pages = 2, 5
                    self.save_catalog()
                    return
                self.pages += 1
            else:
                number = self.front
            self.save_catalog()
            doc, _ = client.get('lawSearch.do', {'target': self.target, 'sort': schema.sort,
                                                'page': number, 'display': PAGE_SIZE}, attempts=1)
            stats = dict(self.stats, list_date_shapes=dict(self.stats['list_date_shapes']))
            invalid = Counter()
            observed, _, entries = list_page(doc, schema, stats, known=set(self.ids),
                                             numbers=self.numbers, invalid=invalid)
            if observed * 2 < len(self.ids):
                raise ValueError('EXTRA_CATALOG_TOTAL_MISMATCH')
            self.ids.update(entries)
            # Known serials were skipped. Count identical malformed rows at most
            # as often as they occurred together, even across front and deep scans.
            self.invalid_rows |= invalid
            stats['list_serial_invalid'] = max(self.stats['list_serial_invalid'], sum(self.invalid_rows.values()))
            self.stats = stats
            self.total = self.catalog_rows
            self.page = 1 + (self.total + PAGE_SIZE - 1) // PAGE_SIZE
            self.refresh['catalog_observed_total'] = observed
            self.refresh['catalog_new_ids'] += len(entries)
            end = number * PAGE_SIZE >= observed
            if deep:
                self.cursor = 2 if end else number + 1
                if end:
                    self.pages = 5
            elif end or not entries:
                self.front = 1
                self.refresh['catalog_checked'] = today
            else:
                self.front += 1
            self.save_catalog()

    def fill_numbers(self, client):
        schema = SCHEMAS[self.target]
        while self.backfill and self.listed:
            doc, _ = client.get('lawSearch.do', {'target': self.target, 'sort': schema.sort,
                                                'page': self.backfill, 'display': PAGE_SIZE})
            numbers = {}
            total, count, _ = list_page(doc, schema, read_diagnostics({}), numbers=numbers)
            if count != min(PAGE_SIZE, max(0, total - (self.backfill - 1) * PAGE_SIZE)):
                raise ValueError('EXTRA_CATALOG_TOTAL_MISMATCH')
            self.numbers.update((sid, number) for sid, number in numbers.items() if sid in self.ids)
            self.backfill = self.backfill + 1 if self.backfill * PAGE_SIZE < total else 0
            self.save_catalog()

    def due(self, day):
        for sid, code in self.failed_reasons.items():
            last = self.checked.get(sid)
            if code in RETRYABLE_DETAIL_CODES:
                delay = 30
            elif code == 'EXTRA_DETAIL_FIELDS_EMPTY':
                delay = 90
            else:
                continue
            if sid in self.pending_review or last is None or (day - date.fromisoformat(last)).days >= delay:
                yield sid

    def prepare_rechecks(self, day):
        today = day.isoformat()
        self.empty_attempts = {sid: d for sid, d in self.empty_attempts.items() if d == today}
        for sid, code in self.failed_reasons.items():
            if code in RETRYABLE_DETAIL_CODES:
                self.checked.setdefault(sid, today)
        if self.failed_reasons or self.detail_state_path.exists():
            self.save_detail_state()
        return len(self.empty_attempts)

    def fetch_details(self, client, day, run):
        review = Review(self.out, day)
        try:
            self._fetch_details(client, day, run, review)
        finally:
            review.save()

    def _fetch_details(self, client, day, run, receipts):
        # A legacy release has raw documents but no source catalog or outcome IDs.
        # Reconcile the recovered documents against the new list before spending detail calls.
        raw_dir = self.out / 'raw'
        if raw_dir.exists() and any(path.stem not in self.ids for path in raw_dir.glob('*.json')):
            raise ValueError('RESUME_SOURCE_INVALID')
        # Keep newest known dates first. Undated entries have no basis for recency priority.
        ordered = sorted(self.ids, key=lambda sid: (self.ids[sid] or '', int(sid)), reverse=True)
        consecutive = 0
        due = set(self.due(day))
        day = day.isoformat()
        for sid in ordered:
            recheck = sid in due
            review = sid in self.pending_review
            empty = recheck and not review and self.failed_reasons[sid] == 'EXTRA_DETAIL_FIELDS_EMPTY'
            previous = self.checked.get(sid)
            if empty and run.empty_count >= 50:
                continue
            if ((sid in self.errors and not recheck) or self.raw_path(sid).is_file()
                    or self.retries.get(sid, {}).get('day') == day):
                continue
            try:
                if recheck:
                    self.checked[sid] = day
                    self.pending_review.pop(sid, None)
                    if empty:
                        self.empty_attempts[sid] = day
                        run.empty_count += 1
                    self.save_detail_state()
                doc, raw = client.get('lawService.do', {'target': self.target, 'ID': sid}, original=True)
                normalized = normalize(doc, self.target, sid)
                excluded = contains_pii(doc)
            except (ValueError, RecursionError) as exc:
                if budget_reason(exc):
                    if recheck:
                        self.restore_checked(sid, previous)
                        if review:
                            self.pending_review[sid] = True
                        if empty:
                            self.empty_attempts.pop(sid)
                            run.empty_count -= 1
                        self.save_detail_state()
                    raise
                code = detail_failure_reason(exc)
                if recheck:
                    shape = 'other_failed'
                    if code in RETRYABLE_DETAIL_CODES:
                        shape = 'request_failed'
                        if review:
                            run.interrupted.setdefault(self, {})[sid] = previous
                    elif code == 'EXTRA_DETAIL_FIELDS_EMPTY':
                        # Only normalize raises this after validating the body and field types.
                        schema = SCHEMAS[self.target]
                        body = object_at(doc, schema.detail_root)
                        shape = ('blank_body' if body[schema.title].strip() and body[schema.number].strip()
                                 else 'blank_title_or_number')
                    run.results[self.target, shape] += 1
                if code in RETRYABLE_DETAIL_CODES:
                    if recheck:
                        self.record(sid, 'FAILED', code)
                    else:
                        run.failures.setdefault(self, {})[sid] = code
                    consecutive += 1
                    if consecutive == DETAIL_FAILURE_LIMIT:
                        run.stopped.add(self.target)
                        break
                    continue
                run.responses += 1
                consecutive = 0
                self.checked[sid] = day
                self.record(sid, 'FAILED', code)
                continue
            run.responses += 1
            consecutive = 0
            if excluded:
                self.record(sid, 'EXCLUDED')
                if recheck:
                    run.results[self.target, 'excluded'] += 1
                    self.failed_reasons.pop(sid)
                    self.checked.pop(sid)
                    self.save_detail_state()
            else:
                missing_date = normalized['date'] is None
                if missing_date:
                    # After an interruption, the raw file tells the loader whether to count this receipt.
                    self.save_catalog(pending_detail_date_missing=sid)
                elif sid == self.pending_detail:
                    self.save_catalog()
                write_raw(self.raw_path(sid), raw)
                receipts.dates[sid] = day
                if recheck:
                    shape = 'received'
                    if self.target == 'detc':
                        body = normalized['body']
                        shape = 'fulltext'
                        if not body['전문'].strip():
                            summary = body['결정요지'].strip()
                            shape = 'summary_only' if summary else 'holding_only'
                            if len(summary) + len(body['판시사항'].strip()) < 50:
                                run.results[self.target, 'short'] += 1
                    run.results[self.target, shape] += 1
                    del self.errors[sid], self.failed_reasons[sid], self.checked[sid]
                    self.save_outcomes({})
                    self.save_detail_state()
                if missing_date:
                    self.stats['detail_date_missing'] += 1
                    self.save_catalog()
                self.clear_retry(sid)

    def counts(self):
        received = sum(self.raw_path(sid).is_file() for sid in self.ids)
        failed = list(self.errors.values()).count('FAILED')
        excluded = len(self.errors) - failed
        reasons = Counter(self.failed_reasons.get(sid, LEGACY_FAILURE_REASON)
                          for sid, status in self.errors.items() if status == 'FAILED')
        missing = [dict(id=sid, case_no=safe_number(self.numbers.get(sid)), status=self.errors[sid],
                        reason=self.failed_reasons.get(sid, '')) for sid in sorted(self.errors, key=int)]
        return {'unreceived': missing, 'unreceived_blank': sum(not e['case_no'] for e in missing),
                'total': self.total, 'listed': len(self.ids), 'received': received, 'failed': failed,
                'excluded': excluded, 'retry_pending': len(self.retries),
                'failed_reasons': dict(sorted(reasons.items())),
                'remaining': None if self.total is None else self.total - received - failed - excluded,
                **self.stats, **self.refresh}


def open_checkpoint(out, target):
    if target == 'trty':
        from bblove_treaty_collect import TreatyCheckpoint
        return TreatyCheckpoint(out)
    return Checkpoint(out, target)


def collect(client, out, day=None, *, attempts=None, stopped=None, results=None):
    day = collection_day() if day is None else day
    treaty = None
    run = DetailRun()
    if stopped is not None:
        run.stopped = stopped
    if results is not None:
        run.results = results
    reason = None
    catalogs = {t: open_checkpoint(out, t) for t in TARGETS if t in SCHEMAS}
    run.empty_count = sum(cp.prepare_rechecks(day) for cp in catalogs.values())
    for target in catalogs:
        before = client.metrics() if attempts is not None else None
        try:
            catalogs[target].refresh_catalog(client, day)
        except (ValueError, RecursionError) as exc:
            if reason := budget_reason(exc):
                return reason
            raise
        finally:
            if before is not None:
                attempts[target] = {'list': client.metrics().get('catalog_request_attempts', 0)
                                    - before.get('catalog_request_attempts', 0), 'detail': 0}
    for target in TARGETS:
        checkpoint = catalogs.get(target) or open_checkpoint(out, target)
        before = client.metrics() if attempts is not None else None
        if target == 'trty':
            treaty = checkpoint
            checkpoint.clear_run_error()
        try:
            if target == 'trty' or not checkpoint.listed:
                checkpoint.fetch_catalog(client)
                if target != 'trty' and checkpoint.listed:
                    checkpoint.scan_day = day.isoformat()
                    checkpoint.cursor, checkpoint.pages = 2, 5
                    checkpoint.refresh['catalog_checked'] = checkpoint.scan_day
                    checkpoint.refresh['catalog_observed_total'] = checkpoint.total
                    checkpoint.save_catalog()
            if target == 'trty':
                checkpoint.fetch_details(client, defer_review=True)
            else:
                checkpoint.fetch_details(client, day, run)
        except (ValueError, RecursionError) as exc:
            if reason := budget_reason(exc):
                break
            if target != 'trty':
                raise
            checkpoint.record_run_error(exc)
        finally:
            if before is not None:
                after = client.metrics()
                attempts[target] = {
                    kind: attempts.get(target, {}).get(kind, 0) + after.get(key, 0) - before.get(key, 0)
                    for kind, key in (('list', 'catalog_request_attempts'), ('detail', 'detail_request_attempts'))
                }
    run.finish(out, day)
    if reason:
        return reason
    if run.stopped and not run.responses:
        raise ValueError('EXTRA_DETAIL_OUTAGE')
    for target, checkpoint in catalogs.items():
        before = client.metrics() if attempts is not None else None
        try:
            checkpoint.fill_numbers(client)
        except (ValueError, RecursionError) as exc:
            if reason := budget_reason(exc):
                return reason
            raise
        finally:
            if before is not None:
                attempts[target]['list'] += (client.metrics().get('catalog_request_attempts', 0)
                                             - before.get('catalog_request_attempts', 0))
    review_received(client, catalogs, day, attempts)
    if treaty:
        treaty.review_received(client, day, attempts)
    return 'DETAILS_ATTEMPTED'
