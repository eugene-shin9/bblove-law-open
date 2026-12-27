"""Collect the two official language versions of tax treaties under the extra ledger."""
from collections import Counter
from datetime import date, timedelta
import os
import re
from shutil import rmtree

from bblove_extra_collect import Review, numeric_count, object_at, pii_rules, serial, strings
from bblove_committee_release import PATTERNS
from bblove_law_all import budget_reason, now, save, write_raw
from bblove_storage import strict_json


LEGACY_QUERIES = ('이중과세', '조세', '탈세', '세무')
QUERIES = (*LEGACY_QUERIES, '납세', '면세')
EXEMPTION_QUERY = '면세'
EXEMPTION_WORDS = ('소득', '운수', '운항', '조세')
LANGUAGES = {'ko': '010202', 'en': '010203'}
REFRESH_WEEKDAY = 5  # Saturday, KST
PAGE_SIZE = 100
ROOT = 'BothTrtyService'
MULTILATERAL_ROOT = 'MultTrtyService'
SERIAL = '조약일련번호'
MAX_SHAPE_PATHS = 60
LENGTH_BINS = ('0', '1-999', '1000-4999', '5000-19999', '20000+')
SAFE_KEY = re.compile(r'[A-Za-z가-힣_][A-Za-z가-힣0-9_ -]{0,63}')
OMITTED_KEY = '(키 생략)'
RUN_ERRORS = frozenset((
    'EXTRA_OBJECT_MISSING', 'EXTRA_SERIAL_INVALID', 'EXTRA_TOTAL_INVALID',
    'REQUEST_FAILED_AFTER_RETRIES', 'TREATY_LIST_FIELD_INVALID', 'TREATY_LIST_ROWS_INVALID',
    'TREATY_LIST_ROW_CONFLICT', 'TREATY_LIST_TOTAL_MISMATCH',
    'TREATY_RECURSION_ERROR', 'TREATY_COLLECTION_FAILED',
))
DETAIL_REASONS = frozenset((
    'EXTRA_OBJECT_MISSING', 'EXTRA_SERIAL_INVALID', 'REQUEST_FAILED_AFTER_RETRIES',
    'TREATY_ROOT_INVALID', 'TREATY_BODY_MISSING', 'TREATY_DETAIL_IDENTITY',
    'TREATY_RECURSION_ERROR', 'TREATY_DETAIL_FAILED',
))


def safe_key(key):
    return key if SAFE_KEY.fullmatch(key) and not pii_rules(key) else OMITTED_KEY


def key_paths(doc):
    def walk(node, parent):
        if isinstance(node, dict):
            for key, value in node.items():
                path = (*parent, safe_key(key))
                yield '.'.join(path)
                yield from walk(value, path)
        elif isinstance(node, list):
            for item in node:
                yield from walk(item, parent)

    paths = set()
    for path in walk(doc, ()):
        paths.add(path)
        if len(paths) == MAX_SHAPE_PATHS:
            break
    return sorted(paths)


def legacy_multilateral_failure(result):
    return (result.get('status') == 'FAILED' and MULTILATERAL_ROOT in result.get('keys', ())
            and 'paths' not in result)


def detail_retry_day(result):
    if 'last_attempt_kst' not in result:
        return date.min  # A failure from an older checkpoint has no known attempt date.
    last = date.fromisoformat(result['last_attempt_kst'])
    return last + timedelta(days=7 if result.get('weekly', result['consecutive'] >= 3) else 1)


def detail_failure(exc, previous, day):
    reason = 'TREATY_RECURSION_ERROR' if isinstance(exc, RecursionError) else str(exc)
    if reason not in DETAIL_REASONS:
        reason = 'TREATY_DETAIL_FAILED'
    streak = previous.get('consecutive', 0) + 1 if previous.get('reason') == reason else 1
    return dict(reason=reason, consecutive=streak, last_attempt_kst=day.isoformat(),
                weekly=previous.get('weekly', previous.get('consecutive', 0) >= 3) or streak >= 3)


def field(row, key):
    value = row.get(key)
    return str(value) if type(value) in (str, int) else ''


def catalog_row(row):
    values = [field(row, '발효일자'), field(row, '관보게제일자') or field(row, '관보게재일자'),
              field(row, '조약구분명')]
    if any(len(value) > 128 or pii_rules(value) for value in values):
        raise ValueError('TREATY_LIST_FIELD_INVALID')
    return values


def listing(doc):
    root = object_at(doc, 'TrtySearch')
    total = numeric_count(root.get('totalCnt'))
    rows = root.get('Trty', [])
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError('TREATY_LIST_ROWS_INVALID')
    return total, rows


def optional_object(row, key):
    value = row.get(key)
    return value if isinstance(value, dict) else {}


def attachment_list(row, key):
    value = row.get(key)
    if isinstance(value, str):
        value = [value]
    return [item for item in value if isinstance(item, str) and item.strip()] if isinstance(value, list) else []


def review_fields(doc, sid):
    record = language_record(doc, sid)
    # Normalization drops malformed attachments. Never accept a partial parse.
    files = next(iter(doc.values())).get('첨부파일', {})
    if not isinstance(files, dict):
        raise ValueError('EXTRA_DETAIL_FIELDS_EMPTY')
    for key in ('첨부파일명', '첨부파일링크'):
        value = files.get(key, [])
        if not isinstance(value, str) and not (
                isinstance(value, list) and all(isinstance(item, str) for item in value)):
            raise ValueError('EXTRA_DETAIL_FIELDS_EMPTY')
    attachments = record['attachments']
    fields = [value for key, value in record.items() if key not in ('root', 'attachments')]
    return fields + [' '.join(attachments['names']), ' '.join(attachments['links'])]


def language_record(doc, sid):
    root = next(iter(doc), None)
    if len(doc) != 1 or root not in (ROOT, MULTILATERAL_ROOT):
        raise ValueError('TREATY_ROOT_INVALID')
    treaty = object_at(doc, root)
    body = object_at(treaty, '조약내용').get('조약내용')
    if not isinstance(body, str):
        raise ValueError('TREATY_BODY_MISSING')
    basic = optional_object(treaty, '조약기본정보')
    identity = basic.get(SERIAL)
    if (root == MULTILATERAL_ROOT or identity not in (None, '')) and serial(identity) != sid:
        raise ValueError('TREATY_DETAIL_IDENTITY')
    info = optional_object(treaty, '추가정보')
    files = optional_object(treaty, '첨부파일')
    return {
        'root': root,
        'number': field(basic, '조약번호'),
        'title_ko': field(basic, '조약명_한글'),
        'title_en': field(basic, '조약명_영문'),
        'kind_code': field(basic, '조약구분코드'),
        'signed': field(basic, '서명일자'),
        'effective': field(basic, '발효일자'),
        'gazette': field(basic, '관보게재일자'),
        'country_ko': field(info, '체결대상국가한글'),
        'country_code': field(info, '국가코드'),
        'field_code': field(info, '양자조약분야코드'),
        'field_name': field(info, '양자조약분야명'),
        'body': body,
        'attachments': {'names': attachment_list(files, '첨부파일명'),
                        'links': attachment_list(files, '첨부파일링크')},
    }


def normalize(sid, row, records):
    fields = ('number', 'title_ko', 'title_en', 'kind_code', 'signed', 'effective', 'gazette',
              'country_ko', 'country_code', 'field_code', 'field_name')
    normalized = {key: next((records[lang][key] for lang in LANGUAGES
                             if lang in records and records[lang][key]), '') for key in fields}
    normalized['effective'] = normalized['effective'] or row[0]
    normalized['gazette'] = normalized['gazette'] or row[1]
    body = {lang: records[lang]['body'] if lang in records else None for lang in LANGUAGES}
    return dict(normalized, id=sid, target='trty', kind_name=row[2], body=body,
                root=next(records[lang]['root'] for lang in LANGUAGES if lang in records),
                body_length={lang: len(text) if text is not None else None for lang, text in body.items()},
                attachments={lang: records[lang]['attachments'] if lang in records else {'names': [], 'links': []}
                             for lang in LANGUAGES})


def length_bin(length):
    return LENGTH_BINS[sum(length >= bound for bound in (1, 1000, 5000, 20000))]


class TreatyCheckpoint:
    def __init__(self, out):
        self.out = out / 'trty'
        self.catalog_path = self.out / 'catalog.json'
        self.errors_path = self.out / 'outcomes.json'
        self.run_error_path = self.out / 'run-error.json'
        self.catalog = (strict_json(self.catalog_path.read_bytes()) if self.catalog_path.exists()
                        else {'active': None, 'pending': None})
        self.active = self.catalog['active']
        self.ids = self.active['ids'] if self.active else {}
        self.errors = strict_json(self.errors_path.read_bytes()) if self.errors_path.exists() else {}
        self.validate()

    def validate(self):
        for snapshot in (self.active, self.catalog['pending']):
            if snapshot:
                restart = snapshot.get('restart', 0)
                if type(restart) is not int or restart < 0:
                    raise ValueError('TREATY_CHECKPOINT_RESTART_INVALID')
        if self.active:
            day = date.fromisoformat(self.active['day'])
            totals = self.active['totals']
            filtered = self.active.get('exemptions_filtered', 0)
            if (tuple(totals) not in (LEGACY_QUERIES, QUERIES)
                    or any(type(n) is not int or n < 0 for n in totals.values())
                    or type(filtered) is not int or not 0 <= filtered <= totals.get(EXEMPTION_QUERY, 0)
                    or not max(n - (filtered if q == EXEMPTION_QUERY else 0)
                               for q, n in totals.items()) <= len(self.ids) <= sum(totals.values()) - filtered):
                raise ValueError('TREATY_CHECKPOINT_TOTAL_INVALID')
            for sid, row in self.ids.items():
                serial(sid)
                if len(row) != 4 or date.fromisoformat(row[3]) > day:
                    raise ValueError('TREATY_CHECKPOINT_ROW_INVALID')
                self.validate_row(row[:3])
        pending = self.catalog['pending']
        if pending:
            day = date.fromisoformat(pending['day'])
            if self.active:
                previous = date.fromisoformat(self.active['day'])
                if day < previous or (day == previous and not self.legacy_catalog()):
                    raise ValueError('TREATY_CHECKPOINT_REFRESH_INVALID')
            for index, (query, entry) in enumerate(pending['queries'].items()):
                if (index >= len(QUERIES) or query != QUERIES[index]
                        or numeric_count(entry['total']) != entry['total']
                        or len(entry['ids']) > entry['total']
                        or (len(entry['ids']) < entry['total'] and
                            (index != len(pending['queries']) - 1 or len(entry['ids']) % PAGE_SIZE))):
                    raise ValueError('TREATY_CHECKPOINT_LIST_INVALID')
                for sid, row in entry['ids'].items():
                    serial(sid)
                    self.validate_row(row)
                if query == EXEMPTION_QUERY:
                    filtered = entry.get('filtered')
                    if (not isinstance(filtered, list)
                            or any(not isinstance(sid, str) or sid not in entry['ids'] for sid in filtered)
                            or len(filtered) != len(set(filtered))):
                        raise ValueError('TREATY_CHECKPOINT_LIST_INVALID')
        for sid, outcome in self.errors.items():
            serial(sid)
            date.fromisoformat(outcome['revision'])
            for lang, result in outcome['languages'].items():
                paths = result.get('paths', [])
                retry_fields = {'reason', 'consecutive', 'last_attempt_kst'}
                if retry_fields.intersection(result) or 'weekly' in result:
                    if (lang not in LANGUAGES or result['status'] != 'FAILED'
                            or not retry_fields <= result.keys() or result['reason'] not in DETAIL_REASONS
                            or type(result.get('weekly', False)) is not bool
                            or type(result['consecutive']) is not int or result['consecutive'] < 1
                            or date.fromisoformat(result['last_attempt_kst']).isoformat() != result['last_attempt_kst']):
                        raise ValueError('TREATY_CHECKPOINT_RETRY_INVALID')
                    detail_retry_day(result)
                if (lang not in LANGUAGES or result['status'] not in ('FAILED', 'EXCLUDED', 'WITHHELD')
                        or (result['status'] == 'WITHHELD' and not
                            any(x['status'] == 'EXCLUDED' for x in outcome['languages'].values()))
                        or (result['status'] == 'EXCLUDED' and
                            (not result['rules'] or set(result['rules']) - PATTERNS.keys()))
                        or any(key != OMITTED_KEY and safe_key(key) != key for key in result.get('keys', []))
                        or not isinstance(paths, list) or len(paths) > MAX_SHAPE_PATHS
                        or any(not isinstance(path, str) or any(
                            key != OMITTED_KEY and safe_key(key) != key for key in path.split('.'))
                               for path in paths)):
                    raise ValueError('TREATY_CHECKPOINT_OUTCOME_INVALID')

    @staticmethod
    def validate_row(row):
        if not isinstance(row, list) or len(row) != 3 or any(
                not isinstance(value, str) or len(value) > 128 or pii_rules(value) for value in row):
            raise ValueError('TREATY_CHECKPOINT_ROW_INVALID')

    def outcomes(self, sid):
        outcome = self.errors.get(sid, {})
        return outcome.get('languages', {}) if outcome.get('revision') == self.ids[sid][3] else {}

    def raw_path(self, sid, lang):
        return self.out / 'raw' / sid / f'{self.ids[sid][3]}-{lang}.json'

    def read_language(self, sid, lang):
        path = self.raw_path(sid, lang)
        if path.is_symlink() or lang in self.outcomes(sid):
            raise ValueError('TREATY_CHECKPOINT_RAW_INVALID')
        raw = path.read_bytes()
        doc = strict_json(raw)
        record = language_record(doc, sid)
        if any(pii_rules(value) for value in strings(doc)):
            raise ValueError('TREATY_CHECKPOINT_PRIVACY')
        return raw, record

    def statuses(self, sid):
        outcomes = self.outcomes(sid)
        return {lang: (outcomes[lang]['status'] if lang in outcomes else
                       'SUCCESS' if self.raw_path(sid, lang).is_file() else 'PENDING')
                for lang in LANGUAGES}

    def details_pending(self):
        return any('PENDING' in self.statuses(sid).values() or
                   any(legacy_multilateral_failure(result) for result in self.outcomes(sid).values())
                   for sid in self.ids)

    def legacy_catalog(self):
        return self.active is not None and tuple(self.active['totals']) == LEGACY_QUERIES

    def next_work_day(self, day):
        if (not self.active or self.legacy_catalog() or self.catalog['pending']
                or self.details_pending() or self.run_error_path.exists()):
            return day
        refresh = max(day, date.fromisoformat(self.active['day']) + timedelta(days=1))
        refresh += timedelta(days=(REFRESH_WEEKDAY - refresh.weekday()) % 7)
        due = [detail_retry_day(result) for sid in self.ids for result in self.outcomes(sid).values()
               if result['status'] == 'FAILED']
        return max(day, min(refresh, *due)) if due else refresh

    def save_catalog(self):
        save(self.catalog_path, self.catalog)

    def clear_run_error(self):
        self.run_error_path.unlink(missing_ok=True)

    def record_run_error(self, exc):
        code = 'TREATY_RECURSION_ERROR' if isinstance(exc, RecursionError) else str(exc)
        save(self.run_error_path, code if code in RUN_ERRORS else 'TREATY_COLLECTION_FAILED')
        pending = self.catalog['pending']
        if pending:
            # A rejected page invalidates the whole search. Keep the generation so recovery
            # cannot restore previously published pages from before this restart.
            pending['queries'] = {}
            pending['restart'] = pending.get('restart', 0) + 1
            self.save_catalog()

    def fetch_catalog(self, client):
        day = now().date()
        pending = self.catalog['pending']
        if pending is None:
            if self.active:
                previous = date.fromisoformat(self.active['day'])
                if (day < previous or (not self.legacy_catalog() and
                        (self.details_pending() or day.weekday() != REFRESH_WEEKDAY or day == previous))):
                    return
            pending = {'day': day.isoformat(), 'queries': {}}
            self.catalog['pending'] = pending
            self.save_catalog()
        queries = pending['queries']
        if not queries and (pending.get('restart') or pending.get('candidate')):
            pending['day'] = day.isoformat()
        for query in QUERIES:
            entry = queries.get(query, {'total': None, 'ids': {}})
            found = entry['ids']
            while len(found) != entry['total']:
                doc, _ = client.get('lawSearch.do', {'target': 'trty', 'search': 1, 'query': query,
                                                     'display': PAGE_SIZE, 'page': 1 + len(found) // PAGE_SIZE})
                total, rows = listing(doc)
                batch = {serial(row.get(SERIAL)): catalog_row(row) for row in rows}
                if (entry['total'] not in (None, total) or len(rows) != min(PAGE_SIZE, total - len(found))
                        or len(batch) != len(rows) or batch.keys() & found.keys()):
                    raise ValueError('TREATY_LIST_TOTAL_MISMATCH')
                entry['total'] = total
                found.update(batch)
                if query == EXEMPTION_QUERY:
                    entry.setdefault('filtered', []).extend(
                        serial(row.get(SERIAL)) for row in rows
                        if not any(word in field(row, '조약명') for word in EXEMPTION_WORDS))
                queries[query] = entry
                self.save_catalog()

        ids = {}
        filtered = set(queries[EXEMPTION_QUERY]['filtered'])
        for query, entry in queries.items():
            for sid, row in entry['ids'].items():
                if sid in ids and ids[sid][:3] != row:
                    raise ValueError('TREATY_LIST_ROW_CONFLICT')
                if query == EXEMPTION_QUERY and sid in filtered:
                    continue
                previous = self.ids.get(sid)
                revision = previous[3] if previous and previous[:2] == row[:2] else pending['day']
                ids[sid] = [*row, revision]
        totals = self.active['totals'] if self.active else {}
        empty = not ids or any(totals.get(q) and not e['total'] for q, e in queries.items())
        reduced = len(ids) * 10 < len(self.ids) * 9
        prior = pending.get('candidate', {})
        observed = {q: e['total'] for q, e in queries.items()}
        confirmed = (prior.get('ids') == sorted(ids) and prior['day'] < pending['day']
                     and (not empty or prior.get('totals') == observed))
        if not ids or ((empty or reduced) and not confirmed):
            if ids:
                pending['candidate'] = dict(day=day.isoformat(), ids=sorted(ids), totals=observed)
            else:
                pending.pop('candidate', None)
            pending['queries'] = {}
            self.save_catalog()
            if path := os.getenv('GITHUB_STEP_SUMMARY'):
                with open(path, 'a') as stream:
                    print('조약 검색 결과 없음' if empty else f'조약 목록 감소 재확인 대기 {len(self.ids)-len(ids)}', file=stream)
            raise ValueError('TREATY_LIST_TOTAL_MISMATCH')
        if path := os.getenv('GITHUB_STEP_SUMMARY'):
            with open(path, 'a') as stream:
                print('trty removed', len(self.ids.keys() - ids.keys()), 'added', len(ids.keys() - self.ids.keys()), file=stream)
        # A same-day migration can change an edition without changing the raw path.
        # Invalidate those receipts only after all new list rows have been checked.
        for sid in ids.keys() & self.ids.keys():
            old, new = self.ids[sid], ids[sid]
            if old[3] == new[3] and old[:2] != new[:2]:
                for lang in LANGUAGES:
                    self.raw_path(sid, lang).unlink(missing_ok=True)
                if self.errors.pop(sid, None) is not None:
                    save(self.errors_path, self.errors)
        self.active = {'day': pending['day'], 'restart': pending.get('restart', 0),
                       'totals': {q: queries[q]['total'] for q in QUERIES}, 'ids': ids,
                       'exemptions_filtered': len(filtered - ids.keys())}
        self.catalog = {'active': self.active, 'pending': None}
        self.ids = ids
        self.save_catalog()
        self.prune()

    def prune(self):
        kept = {}
        for sid in self.ids:
            if self.outcomes(sid):
                kept[sid] = self.errors[sid]
            else:
                english = self.errors.get(sid, {}).get('languages', {}).get('en', {})
                if english.get('status') == 'FAILED':
                    # The retry limit is per serial, even when the catalog changes its revision.
                    kept[sid] = {'revision': self.ids[sid][3], 'languages': {'en': english}}
        self.errors = kept
        if self.errors_path.exists() or self.errors:
            save(self.errors_path, self.errors)
        raw_dir = self.out / 'raw'
        if raw_dir.exists():
            for folder in raw_dir.iterdir():
                if folder.name not in self.ids:
                    rmtree(folder)
                    continue
                keep = {self.raw_path(folder.name, lang) for lang in LANGUAGES}
                for path in folder.iterdir():
                    if path not in keep:
                        path.unlink()

    def record(self, sid, lang, result):
        outcomes = {**self.outcomes(sid), lang: result}
        withheld = []
        if result['status'] == 'EXCLUDED':
            for other, status in self.statuses(sid).items():
                if status == 'SUCCESS':
                    outcomes[other] = {'status': 'WITHHELD'}
                    withheld.append(self.raw_path(sid, other))
        self.errors[sid] = {'revision': self.ids[sid][3], 'languages': outcomes}
        save(self.errors_path, self.errors)
        for path in withheld:
            path.unlink(missing_ok=True)

    def clear_failure(self, sid, lang):
        outcome = self.errors[sid]
        del outcome['languages'][lang]
        if not outcome['languages']:
            del self.errors[sid]
        save(self.errors_path, self.errors)

    def review_received(self, client, day, attempts=None):
        review = Review(self.out, day)
        if day.weekday() != REFRESH_WEEKDAY:
            review.report('trty', 0)
            return
        queue = []
        for sid, row in self.ids.items():
            for lang, status in self.statuses(sid).items():
                path = self.raw_path(sid, lang)
                key = f'{sid}/{path.name}'
                if status == 'SUCCESS' and review.due(key, row[3]):
                    queue.append((review.dates.get(key, row[3]), sid, lang, key))
        remaining = len(queue)
        for _, sid, lang, key in sorted(queue):
            if review.state['calls'] >= 100 or review.state['streak'] >= 10:
                break
            params = {'target': 'trty', 'ID': sid, 'chrClsCd': LANGUAGES[lang]}
            if not review.check(client, key, self.raw_path(sid, lang), params,
                                lambda doc: review_fields(doc, sid), attempts):
                break
            remaining -= 1
        review.report('trty', remaining)

    def fetch_details(self, client, *, defer_review=False):
        day = now().date()
        review = Review(self.out, day)
        try:
            self._fetch_details(client, review)
        finally:
            review.save()
        if not defer_review:
            self.review_received(client, day)

    def _fetch_details(self, client, review):
        for sid in sorted(self.ids, key=int):
            for lang, status in self.statuses(sid).items():
                previous = self.outcomes(sid).get(lang, {})
                retry = status == 'FAILED'
                if status != 'PENDING' and not retry:
                    continue
                path = self.raw_path(sid, lang)
                if retry and path.is_file():
                    # Recover an original saved just before a previous run stopped.
                    if 'EXCLUDED' in self.statuses(sid).values():
                        self.record(sid, lang, {'status': 'WITHHELD'})
                        path.unlink()
                    else:
                        self.clear_failure(sid, lang)
                    continue
                day = now().date()
                if retry and day < detail_retry_day(previous):
                    continue
                failure = {'status': 'FAILED', 'keys': []}
                try:
                    doc, raw = client.get('lawService.do', {'target': 'trty', 'ID': sid,
                                                           'chrClsCd': LANGUAGES[lang]},
                                          original=True, attempts=1)
                    try:
                        language_record(doc, sid)
                    except ValueError:
                        failure['keys'] = sorted({safe_key(key) for key in doc if key != ROOT})
                        if MULTILATERAL_ROOT in doc:
                            failure['paths'] = []
                            failure['paths'] = key_paths(doc)
                        raise
                    rules = sorted({rule for value in strings(doc) for rule in pii_rules(value)})
                except (ValueError, RecursionError) as exc:
                    if budget_reason(exc):
                        raise
                    failure.update(detail_failure(exc, previous, day))
                    self.record(sid, lang, failure)
                    continue
                if rules:
                    self.record(sid, lang, {'status': 'EXCLUDED', 'rules': rules})
                elif 'EXCLUDED' in self.statuses(sid).values():
                    self.record(sid, lang, {'status': 'WITHHELD'})
                else:
                    write_raw(path, raw)
                    review.dates[f"{sid}/{path.name}"] = day.isoformat()
                    if retry:
                        self.clear_failure(sid, lang)

    def release_records(self):
        for sid, row in self.ids.items():
            statuses = self.statuses(sid)
            if 'PENDING' in statuses.values() or 'EXCLUDED' in statuses.values():
                continue
            raw, records = {}, {}
            for lang, status in statuses.items():
                if status == 'SUCCESS':
                    raw[lang], records[lang] = self.read_language(sid, lang)
            if records:
                yield sid, raw, normalize(sid, row, records)

    def counts(self):
        pending = self.catalog['pending']
        progress = {q: {'total': entry['total'], 'listed': len(entry['ids'])}
                    for q, entry in pending['queries'].items()} if pending else {}
        row = {
            'total': len(self.ids) if self.active else None, 'listed': len(self.ids),
            'received': 0, 'failed': 0, 'excluded': 0,
            'remaining': len(self.ids) if self.active else None,
            'catalog_day': self.active['day'] if self.active else None,
            'search_totals': self.active['totals'] if self.active else {},
            'treaty_query_filtered': {EXEMPTION_QUERY: self.active.get('exemptions_filtered', 0)}
                                     if self.active and not self.legacy_catalog() else {},
            'search_progress': progress,
            'language_status': {lang: dict.fromkeys(('SUCCESS', 'FAILED', 'EXCLUDED', 'WITHHELD', 'PENDING'), 0)
                                for lang in LANGUAGES},
            'english_missing': 0, 'korean_body_missing': 0,
            'unexpected_roots': {}, 'unexpected_shapes': [], 'privacy_rules': {}, 'fields': [],
            'korean_body_lengths': {label: {'count': 0, 'with_attachments': 0} for label in LENGTH_BINS},
        }
        if pending:
            row['pending_catalog_day'] = pending['day']
        if self.run_error_path.exists():
            error = strict_json(self.run_error_path.read_bytes())
            if not isinstance(error, str) or error not in RUN_ERRORS:
                raise ValueError('TREATY_RUN_ERROR_INVALID')
            row['error'] = error
        roots, privacy = Counter(), Counter()
        shapes = set()
        for sid in self.ids:
            statuses = self.statuses(sid)
            rules = set()
            for lang, status in statuses.items():
                row['language_status'][lang][status] += 1
            for outcome in self.outcomes(sid).values():
                roots.update(outcome.get('keys', []))
                shapes.update(outcome.get('paths', ()))
                rules.update(outcome.get('rules', []))
            privacy.update(rules)
            if 'PENDING' in statuses.values():
                continue
            row['remaining'] -= 1
            if 'EXCLUDED' in statuses.values():
                row['excluded'] += 1
            elif 'SUCCESS' in statuses.values():
                row['received'] += 1
            else:
                row['failed'] += 1

        fields = Counter()
        for _, _, record in self.release_records():
            fields[(record['field_code'], record['field_name'])] += 1
            length = record['body_length']['ko']
            row['english_missing'] += length is not None and record['body']['en'] is None
            if length is None:
                continue
            row['korean_body_missing'] += length == 0
            bucket = row['korean_body_lengths'][length_bin(length)]
            bucket['count'] += 1
            bucket['with_attachments'] += any(
                files['names'] or files['links'] for files in record['attachments'].values())
        row['fields'] = [{'code': code, 'name': name, 'count': count}
                         for (code, name), count in sorted(fields.items())]
        row['unexpected_roots'], row['privacy_rules'] = dict(roots), dict(privacy)
        row['unexpected_shapes'] = sorted(shapes)[:MAX_SHAPE_PATHS]
        failures = []
        for sid in sorted(self.ids, key=int):
            result = self.outcomes(sid).get('en', {})
            if result.get('status') == 'FAILED':
                failures.append({'id': sid, 'reason': result.get('reason', 'UNKNOWN'),
                                 'consecutive': result.get('consecutive', 0),
                                 'last_attempt_kst': result.get('last_attempt_kst')})
        row['en_failures'] = failures
        return row
