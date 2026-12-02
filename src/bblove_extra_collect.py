"""Resumable collection of treaties, interpretations and Constitutional Court decisions."""
from dataclasses import dataclass
from datetime import date
from html import unescape
import re
import time

from bblove_committee_release import gate
from bblove_law_all import Client, budget_reason, save, write_raw
from bblove_precedent_collect import save_manifest
from bblove_storage import strict_json


PAGE_SIZE = 100
EXTRA_DAILY_LIMITS = (2000, 2000, 2000, 3000, 3000, 3000, 3000)
EXTRA_PUBLIC_COMBINED_LIMIT = 6900
REQUEST_INTERVAL_SECONDS = 1
# 3,000 calls × 1 s + 2,400 s for slow responses, retries and the last request's deadline reserve.
COLLECTION_SECONDS = 5400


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
    if not isinstance(value, str) or not re.fullmatch(r'(?:[0-9]{8}|[0-9]{4}\.[0-9]{2}\.[0-9]{2})', value):
        raise ValueError('EXTRA_DATE_INVALID')
    return date.fromisoformat(value.replace('.', '')).isoformat()


def object_at(doc, key):
    value = doc.get(key)
    if not isinstance(value, dict):
        raise ValueError('EXTRA_OBJECT_MISSING')
    return value


def list_page(doc, schema):
    root = object_at(doc, schema.list_root)
    total = numeric_count(root.get('totalCnt'))
    rows = root.get(schema.rows, [])
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list):
        raise ValueError('EXTRA_LIST_ROWS_INVALID')
    entries = []
    for row in rows:
        if (not isinstance(row, dict)
                or any(not isinstance(row.get(key), str) or not row[key].strip()
                       for key in (schema.number, schema.title))):
            raise ValueError('EXTRA_LIST_ROW_INVALID')
        entries.append((serial(row.get(schema.serial)), iso_date(row.get(schema.list_date))))
    return total, entries


def normalize(doc, target, sid):
    schema = SCHEMAS[target]
    body = object_at(doc, schema.detail_root)
    if serial(body.get(schema.serial)) != sid:
        raise ValueError('EXTRA_DETAIL_IDENTITY')
    if any(not isinstance(body.get(key), str)
           for key in (schema.title, schema.number, *schema.body)):
        raise ValueError('EXTRA_DETAIL_FIELDS_MISSING')
    if (not all(body[key].strip() for key in (schema.title, schema.number))
            or not any(body[key].strip() for key in schema.body)
            or (target == 'detc' and not body['전문'].strip())):
        raise ValueError('EXTRA_DETAIL_FIELDS_EMPTY')
    return {'id': sid, 'target': target, 'date': iso_date(body.get(schema.detail_date)),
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
    return gate({'value': value, 'decoded': decoded, 'visible': re.sub(r'<[^<>]*>', '', decoded)})


def contains_pii(doc):
    # Scan all source strings, including keys and fields outside the normalized projection.
    return any(pii_rules(value) for value in strings(doc))


class Checkpoint:
    def __init__(self, out, target):
        self.out = out / target
        self.target = target
        self.catalog_path = self.out / 'catalog.json'
        self.errors_path = self.out / 'outcomes.json'
        self.total, self.page, self.ids = None, 1, {}
        self.errors = {}
        if self.catalog_path.exists():
            catalog = strict_json(self.catalog_path.read_bytes())
            self.total, self.page, self.ids = (catalog[k] for k in ('total', 'page', 'ids'))
            if (self.total != numeric_count(self.total) or len(self.ids) > self.total
                    or self.page != 1 + (len(self.ids) + PAGE_SIZE - 1) // PAGE_SIZE):
                raise ValueError('EXTRA_CHECKPOINT_INVALID')
            for sid, day in self.ids.items():
                serial(sid)
                date.fromisoformat(day)
        if self.errors_path.exists():
            self.errors = strict_json(self.errors_path.read_bytes())
            if (not self.listed or self.errors.keys() - self.ids.keys()
                    or any(value not in ('FAILED', 'EXCLUDED') for value in self.errors.values())):
                raise ValueError('EXTRA_CHECKPOINT_OUTCOMES_INVALID')

    @property
    def listed(self):
        return self.total is not None and len(self.ids) == self.total

    def raw_path(self, sid):
        return self.out / 'raw' / f'{sid}.json'

    def record(self, sid, status):
        self.errors[sid] = status
        save(self.errors_path, self.errors)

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
            try:
                total, entries = list_page(doc, schema)
                expected = min(PAGE_SIZE, total - len(self.ids))
                new = dict(entries)
                if ((self.total is not None and self.total != total) or len(entries) != expected
                        or len(new) != len(entries) or new.keys() & self.ids.keys()):
                    raise ValueError('EXTRA_CATALOG_TOTAL_MISMATCH')
            except ValueError:
                # Offset pagination may drift between runs. Rebuild the incomplete catalog next time.
                self.catalog_path.unlink(missing_ok=True)
                raise
            self.total = total
            self.ids.update(new)
            if entries:
                self.page += 1
            save_manifest(self.catalog_path, {'total': self.total, 'page': self.page, 'ids': self.ids})

    def fetch_details(self, client):
        # A legacy release has raw documents but no source catalog or outcome IDs.
        # Reconcile the recovered documents against the new list before spending detail calls.
        raw_dir = self.out / 'raw'
        if raw_dir.exists() and any(path.stem not in self.ids for path in raw_dir.glob('*.json')):
            raise ValueError('RESUME_SOURCE_INVALID')
        ordered = sorted(self.ids, key=lambda sid: (self.ids[sid], int(sid)), reverse=True)
        for sid in ordered:
            if sid in self.errors or self.raw_path(sid).is_file():
                continue
            try:
                doc, raw = client.get('lawService.do', {'target': self.target, 'ID': sid}, original=True)
                normalize(doc, self.target, sid)
                excluded = contains_pii(doc)
            except (ValueError, RecursionError) as exc:
                if budget_reason(exc):
                    raise
                self.record(sid, 'FAILED')
                continue
            if excluded:
                self.record(sid, 'EXCLUDED')
            else:
                write_raw(self.raw_path(sid), raw)

    def counts(self):
        received = sum(self.raw_path(sid).is_file() for sid in self.ids)
        failed = list(self.errors.values()).count('FAILED')
        excluded = len(self.errors) - failed
        return {'total': self.total, 'listed': len(self.ids), 'received': received, 'failed': failed,
                'excluded': excluded,
                'remaining': None if self.total is None else self.total - received - failed - excluded}


def open_checkpoint(out, target):
    if target == 'trty':
        from bblove_treaty_collect import TreatyCheckpoint
        return TreatyCheckpoint(out)
    return Checkpoint(out, target)


def collect(client, out, *, attempts=None):
    for target in TARGETS:
        checkpoint = open_checkpoint(out, target)
        before = client.metrics() if attempts is not None else None
        if target == 'trty':
            checkpoint.clear_run_error()
        try:
            checkpoint.fetch_catalog(client)
            checkpoint.fetch_details(client)
        except (ValueError, RecursionError) as exc:
            if reason := budget_reason(exc):
                return reason
            if target != 'trty':
                raise
            checkpoint.record_run_error(exc)
        finally:
            if before is not None:
                after = client.metrics()
                attempts[target] = {
                    kind: after.get(key, 0) - before.get(key, 0)
                    for kind, key in (('list', 'catalog_request_attempts'), ('detail', 'detail_request_attempts'))
                }
    return 'DETAILS_ATTEMPTED'
