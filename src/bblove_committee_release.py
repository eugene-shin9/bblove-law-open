"""Public committee projection and fail-closed gate. No transport or source text logging."""
from collections import Counter
import json
from pathlib import Path
import re
import unicodedata
from bblove_precedent_collect import validated, verify_cache, committee_url, identifier
from bblove_storage import digest, strict_json
from bblove_v107_pilot import check_date

KIND = 'committee-summary-raw'
# Records that trip a pattern are always excluded; publication halts only when the excluded
# share exceeds this percentage. The 40-record decc sample showed 1 exclusion (2.5%), so a 1%
# halt would block every release; 5% still stops a systematic leak.
EXCLUSION_HALT_PERCENT = 5
FIELDS = ('source', 'id', 'case_no', 'committee', 'agency', 'decided', 'disposed',
          'title', 'holding', 'order', 'claim', 'type_name', 'type_code', 'official_url')
PATTERNS = {
    'RESIDENT_OR_FOREIGN_ID': r'(?<!\d)\d{6}[ -]?[1-8]\d{6}(?!\d)',
    'PHONE': r'(?<!\d)0(?:1[016789]|2|[3-6][1-5]|70)[ -]?\d{3,4}[ -]?\d{4}(?!\d)',
    'EMAIL': r'(?<![\w.+-])[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}(?!\w)',
    # At least three groups; excludes YYYY-MM-DD, case numbers, amounts and article numbers.
    'ACCOUNT': r'(?<![\d-])(?:\d{2,6}-\d{2,6}-\d{3,8}(?:-\d{1,6})?)(?![\d-])',
    # Same strings and spans as the former \s*(?:번호)?\s*[:：]?\s* form, whose three adjacent \s* runs
    # backtracked in cubic time on a long blank after the context word.
    'ACCOUNT_CONTEXT': r'(?:계좌|account)\s*(?:번호\s*)?(?:[:：]\s*)?\d{10,16}(?!\d)',
    # ACCOUNT glued to a preceding word by a hyphen (bank-110-123-456789), which ACCOUNT's lookbehind skips.
    'ACCOUNT_PREFIXED': r'(?<=[^\d\s-]-)(?:\d{2,6}-\d{2,6}-\d{3,8}(?:-\d{1,6})?)(?![\d-])',
    # Context word, then two to six runs of digits (any length) split by one repeated blank, dot or hyphen.
    # gate() keeps a match only when it holds 10-16 digits and its first three runs are not a date; other
    # users of PATTERNS see the bare pattern without that filter.
    'ACCOUNT_CONTEXT_SPLIT': r'(?:계좌|account)\s*(?:번호\s*)?(?:[:：]\s*)?\d+([ .-])\d+(?:\1\d+){0,4}(?!\d)',
}


# Detection runs on a normalized copy (stored bytes never change): full-width digits/hyphens (NFKC),
# every Unicode dash/minus and spacing variant become ASCII, zero-width characters disappear, so
# 0１0－1234–5678 or 010\u200b-1234 cannot slip past the ASCII patterns.
_DASHES = dict.fromkeys(map(ord, '\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe58\ufe63\uff0d\u30fc\u2027'), '-')
_INVISIBLE = dict.fromkeys(map(ord, '\u200b\u200c\u200d\u2060\ufeff\u00ad'), None)


def pii_text(value):
    text = unicodedata.normalize('NFKC', value).translate(_INVISIBLE).translate(_DASHES)
    return re.sub(r'[\u00a0\u2000-\u200a\u202f\u3000]', ' ', text)


# A second normalized copy; gate() reports the union of both. Here the soft hyphen and rarer dash look-alikes
# become '-' instead of vanishing or staying, so 110\u00ad123\u00ad456789 and 110ㅡ123ㅡ456789 keep the ACCOUNT
# shape. NFKC has already turned ㅡ (U+3161) and halfwidth ㅡ (U+FFDA) into U+1173, so the table lists U+1173.
# The first copy stays unchanged: an extra '-' changes what lookarounds such as ACCOUNT's (?<![\d-]) see.
_DASHES_WIDE = {**_DASHES, **dict.fromkeys(map(ord, '\u00ad\u2043\u02d7\u2e3a\u2e3b\u1173'), '-')}
_INVISIBLE_KEPT = {k: v for k, v in _INVISIBLE.items() if k not in _DASHES_WIDE}


def pii_text_dash(value):
    text = unicodedata.normalize('NFKC', value).translate(_INVISIBLE_KEPT).translate(_DASHES_WIDE)
    return re.sub(r'[\u00a0\u2000-\u200a\u202f\u3000]', ' ', text)


def account_split(text):
    """ACCOUNT_CONTEXT_SPLIT counts: 10-16 digits in all, first three groups not YYYY, 1-12, 1-31."""
    groups = re.findall(r'\d+', text)
    date = (len(groups) >= 3 and len(groups[0]) == 4 and len(groups[1]) <= 2 and len(groups[2]) <= 2
            and 1 <= int(groups[1]) <= 12 and 1 <= int(groups[2]) <= 31)
    return 10 <= sum(map(len, groups)) <= 16 and not date


def gate(row):
    codes = set()
    for key, value in row.items():
        if not isinstance(value, str) or key in ('id', 'source', 'decided', 'disposed', 'official_url'):
            continue
        plain, dashed = pii_text(value), pii_text_dash(value)
        for text in (plain,) if dashed == plain else (plain, dashed):
            for code, pattern in PATTERNS.items():
                for match in re.finditer(pattern, text, re.I):
                    if code in ('ACCOUNT', 'ACCOUNT_PREFIXED') and re.fullmatch(r'\d{4}-\d{2}-\d{2}', match[0]):
                        continue
                    if code == 'ACCOUNT_CONTEXT_SPLIT' and not account_split(match[0]):
                        continue
                    codes.add(code)
                    break
    return sorted(codes)


def record_bytes(row):
    return json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def validate_record(row):
    if not isinstance(row, dict) or set(row) != set(FIELDS) or row['source'] != 'decc':
        raise ValueError('COMMITTEE_RECORD_SHAPE')
    if any(not isinstance(row[k], str) for k in FIELDS if k != 'disposed'):
        raise ValueError('COMMITTEE_RECORD_TYPE')
    if not re.fullmatch(r'[0-9]+', row['id']) or not all(row[k].strip() for k in ('title','case_no','committee')):
        raise ValueError('COMMITTEE_IDENTITY')
    for key in ('decided', 'disposed'):
        value = row[key]
        if key == 'disposed' and value is None:
            continue
        if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
            raise ValueError('COMMITTEE_DATE')
        check_date(value.replace('-', ''), key)
    if committee_url({'행정심판례상세링크':row['official_url']}, row['id']) != row['official_url']:
        raise ValueError('COMMITTEE_URL')
    if gate(row):
        raise ValueError('COMMITTEE_PRIVACY_GATE')
    return row


def committee_ready(manifest):
    catalogs = manifest.get('catalogs', {})
    incremental = manifest.get('incremental')
    return (set(catalogs) == {'decc'} and catalogs['decc']['complete']
            and (not incremental or incremental.get('complete') and
                 incremental.get('recovery', {}).get('complete', True))
            and not any(entry['status'] == 'PENDING' for entry in manifest['documents']))


COUNT_FIELDS = ('total', 'accepted', 'excluded', 'source_total')
RECONCILE_FIELDS = ('disappeared', 'excluded', 'duplicates')


class CommitteeCountError(ValueError):
    def __init__(self, code, counts, increment_totals=None):
        super().__init__(code)
        # Never interpolate untrusted field values, including malformed numeric strings.
        def safe(value):
            return value if type(value) is int else -1

        self.numbers = {key: safe(counts.get(key)) for key in COUNT_FIELDS}
        total, excluded = self.numbers['total'], self.numbers['excluded']
        self.numbers['exclusion_percent'] = (
            round(excluded * 100 / total, 6) if total > 0 and 0 <= excluded <= total
            else 0 if total == excluded == 0 else -1)
        self.numbers['increments'] = len(increment_totals) if increment_totals is not None else -1
        self.numbers['increment_totals'] = [safe(n) for n in increment_totals or ()]


def check_counts(manifest, increment_totals=None):
    def fail(reason):
        raise CommitteeCountError(reason, manifest, increment_totals)

    if any(type(manifest.get(k)) is not int or manifest[k] < 0 for k in COUNT_FIELDS):
        fail('COMMITTEE_COUNTS_TYPE')
    reconcile = manifest.get('source_reconcile', dict(disappeared=0, excluded=manifest['excluded'], duplicates=0))
    if (not isinstance(reconcile, dict) or set(reconcile) != set(RECONCILE_FIELDS)
            or any(type(n) is not int or n < 0 for n in reconcile.values())):
        fail('COMMITTEE_COUNTS_TYPE')
    total, accepted, excluded, source_total = (manifest[k] for k in COUNT_FIELDS)
    if accepted + excluded != total or reconcile['excluded'] != excluded:
        fail('COMMITTEE_COUNTS_SUM')
    if excluded * 100 > total * EXCLUSION_HALT_PERCENT:
        fail('COMMITTEE_EXCLUSION_RATE')
    if source_total + reconcile['disappeared'] != total or reconcile['duplicates'] != 0:
        fail('COMMITTEE_SOURCE_TOTAL')


def disappeared_from_source(source, manifest, round_number, source_total):
    """Count absences only when verified pages cover the entire latest listing."""
    current = {identifier(row, 'decc') for page in manifest['pages']
               if page['target'] == 'decc' and page.get('round', 0) == round_number
               for row in strict_json((source / page['path']).read_bytes())['rows']}
    if len(current) != source_total:
        return 0  # An overlap stop proves nothing about IDs farther down the list.
    return len({entry['id'] for entry in manifest['documents']} - current)


def export(source, dest):
    source, dest = Path(source), Path(dest)
    m = strict_json((source / 'manifest.json').read_bytes())
    verify_cache(source, m)
    if not committee_ready(m):
        raise ValueError('COMMITTEE_INCOMPLETE')
    accepted, reasons, excluded = [], Counter(), 0
    for entry in sorted(m['documents'], key=lambda e: e['id']):
        if entry['target'] != 'decc':
            raise ValueError('COMMITTEE_TARGET')
        if entry['status'] != 'SUCCESS':
            excluded += 1
            reasons['SOURCE_NOT_SUCCESS'] += 1
            continue
        detail = strict_json((source / entry['path']).read_bytes())
        value = validated(entry['row'], detail, 'decc', entry['kind'])
        row = {k:value[k] for k in FIELDS}
        codes = gate(row)
        if codes:
            excluded += 1
            reasons.update(codes)
            continue
        validate_record(row)
        accepted.append(row)
    total = len(m['documents'])
    catalog = m['catalogs']['decc']
    increment_totals = [snapshot['total'] for snapshot in catalog.get('increments', [])]
    source_total = increment_totals[-1] if increment_totals else catalog['total']
    disappeared = (disappeared_from_source(source, m, len(increment_totals), source_total)
                   if source_total < total else 0)
    # Duplicates within a round are rejected by verify_cache. Repeated IDs across rounds
    # already share one cached document. Excluded records still count toward total.
    manifest = dict(kind=KIND, format_version=1, total=total, accepted=len(accepted), excluded=excluded,
                    exclusion_reasons=dict(sorted(reasons.items())),
                    source_total=source_total,
                    source_reconcile=dict(disappeared=disappeared, excluded=excluded, duplicates=0),
                    records={r['id']:digest(record_bytes(r)) for r in accepted})
    check_counts(manifest, increment_totals)
    dest.mkdir(parents=True, exist_ok=False)
    (dest/'records.jsonl').write_bytes(b''.join(record_bytes(r)+b'\n' for r in accepted))
    (dest/'committee-manifest.json').write_bytes(record_bytes(manifest)+b'\n')
    verify(dest)
    return manifest


def verify(source):
    source = Path(source)
    allowed = {'records.jsonl','committee-manifest.json','release-info.json','SHA256SUMS','d1-loaded.json'}
    if any(p.name not in allowed or not p.is_file() or p.is_symlink() for p in source.iterdir()):
        raise ValueError('COMMITTEE_INVENTORY')
    m = strict_json((source/'committee-manifest.json').read_bytes())
    if m.get('kind') != KIND or m.get('format_version') != 1:
        raise ValueError('COMMITTEE_KIND')
    check_counts(m)
    reasons=m.get('exclusion_reasons')
    if not isinstance(reasons,dict) or set(reasons)-set(PATTERNS)-{'SOURCE_NOT_SUCCESS'} or any(type(n) is not int or n < 1 for n in reasons.values()):
        raise ValueError('COMMITTEE_REASONS')
    rows, hashes = [], {}
    for raw in (source/'records.jsonl').read_bytes().splitlines():
        row = validate_record(strict_json(raw))
        if row['id'] in hashes or raw != record_bytes(row):
            raise ValueError('COMMITTEE_DUPLICATE_OR_ENCODING')
        rows.append(row)
        hashes[row['id']] = digest(raw)
    if len(rows) != m['accepted'] or hashes != m.get('records'):
        raise ValueError('COMMITTEE_HASH')
    return rows
