"""Resumable summary-only DRF collection. CLI is live; tests inject Client transport.

Live law.go.kr shapes (probes 2026-10-29) decide what each entry can be:
- prec rows from 데이터출처명 '대법원' have a JSON detail (판시사항·판결요지) -> kind 'detail';
  rows from '국세법령정보시스템' have no DRF detail (case number '대법원-2025-두-34754',
  사건명 is a one-line gist) -> kind 'listing' (the list row itself is stored);
  every other source (e.g. 근로복지공단산재판례 with empty numbers) -> kind 'skipped'.
- ntsCgmExpc has no DRF detail at all -> always 'listing'.
- ttSpecialDecc has a JSON detail -> 'detail'.
A 'detail' entry whose detail says "not found" falls back to 'listing' when the list row
carries a title; otherwise it fails with DETAIL_NOT_FOUND.

Never persist complete responses: retain exact JSON key/value bytes ONLY for the
allowlisted summary fields. A manifest SHA covers those stored bytes, not the
discarded judgment. Existing Client, atomic save, strict JSON and date gates are
shared with the current-law collector.
"""
import argparse
import hashlib
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import time
import tempfile
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit, urlunsplit

from bblove_law_all import (BUDGET_REASONS, DAILY_CALL_CAP, Client, DailyLedgerError,
                            collector_daily_calls, finish_daily_calls, now, save, stamp, today)
from bblove_quality import credential_markers
from bblove_precedent_scope import tax_reasons
from bblove_storage import digest, strict_json
from bblove_tax_p3_editions import page_text
from bblove_v107_pilot import check_date, records, sanitized, text

PRECEDENT_DAILY_LIMITS = (300, 100, 300, 3000, 3000, 3000, 3000)


def precedent_daily_ceiling(day):
    return PRECEDENT_DAILY_LIMITS[day.weekday()]


DEFAULT_TARGETS = ('prec', 'ntsCgmExpc', 'ttSpecialDecc')
TARGETS = DEFAULT_TARGETS + ('decc',)
FIELDS = {
    'decc': ('행정심판재결례일련번호', '행정심판례일련번호', '사건명', '사건번호', '의결일자',
             '처분일자', '처분청', '재결청', '재결구분명', '재결구분코드', '재결례유형명',
             '재결례유형코드', '행정심판례상세링크', '재결요지', '주문', '청구취지', 'summary_status'),
    'prec': ('판례일련번호', '판례정보일련번호', '사건번호', '법원명', '선고일자', '데이터출처명',
             '사건명', '사건종류명', '사건종류', '판시사항', '판결요지', '참조조문',
             'issues', 'holding', 'summary_status'),
    'ntsCgmExpc': ('법령해석일련번호', '법령해석례일련번호', '일련번호', '안건번호',
                   '문서번호', '안건명', '제목', '회신일자', '해석일자', '생산일자',
                   '질의요지', '질의내용', '회신', '회신내용', '답변요지', '관련법령', '법령해석상세링크'),
    'ttSpecialDecc': ('특별행정심판재결례일련번호', '청구번호', '의결일자',
                      '재결구분명', '재결례유형명', '세목', '사건명', '재결요지', '관련법령'),
}
# Row array key inside the lawSearch.do root, as law.go.kr returns it (probe 2026-10-29:
# PrecSearch.prec, CgmExpc.cgmExpc, Decc.decc). The target name is accepted first.
ROW_KEYS = {'decc': ('decc',), 'prec': ('prec',), 'ntsCgmExpc': ('cgmExpc', 'expc'), 'ttSpecialDecc': ('decc',)}
ID_KEYS = {'decc': ('행정심판재결례일련번호', '행정심판례일련번호'), 'prec': ('판례일련번호', '판례정보일련번호'),
           'ntsCgmExpc': ('법령해석일련번호', '법령해석례일련번호', '일련번호'),
           'ttSpecialDecc': ('특별행정심판재결례일련번호',)}
ERROR_CODES = frozenset(('RECONCILE_REQUIRES_FINISHED_BASE', 'CATALOG_ROOT_INVALID', 'CATALOG_TOTAL_DROPPED', 'CATALOG_COUNT_CHANGED', 'CATALOG_ROW_INVALID',
    'CATALOG_DUPLICATE_ID', 'CATALOG_INCOMPLETE', 'ID_INVALID', 'DATE_FORMAT_INVALID',
    'CONTROL_CHARACTER',
    'TITLE_MISSING', 'CASE_OR_COURT_INVALID', 'INTERPRETATION_NUMBER_MISSING',
    'LIST_DETAIL_MISMATCH', 'SUMMARY_EMPTY', 'SUMMARY_OBJECT_MISSING', 'NONSCALAR_SUMMARY_FIELD',
    'CACHE_PATH_INVALID_OR_DUPLICATE', 'CACHE_PATH_INVALID', 'CACHE_SHA_MISMATCH',
    'CACHE_INVENTORY_MISMATCH', 'CACHE_ID_DUPLICATE_OR_MISMATCH', 'CREDENTIAL_MARKER',
    'MANIFEST_SCHEMA_INVALID', 'CACHE_SUMMARY_FIELDS_INVALID', 'CACHE_CATALOG_PAGE_GAP',
    'CACHE_CATALOG_TOTAL_MISMATCH', 'CACHE_CATALOG_DOCUMENT_MISMATCH',
    'INTERPRETATION_URL_INVALID', 'INTERPRETATION_URL_MISSING',
    'TRIBUNAL_NUMBER_INVALID', 'TRIBUNAL_METADATA_MISSING',
    'TRIBUNAL_URL_INVALID', 'TRIBUNAL_URL_MISSING',
    'CREDENTIAL_BEARING_SUMMARY', 'REQUEST_FAILED_AFTER_RETRIES',
    'DATE_IN_FUTURE', 'DETAIL_NOT_FOUND', 'SOURCE_NOT_COLLECTED', 'CACHE_KIND_INVALID')) | BUDGET_REASONS
# Permanent for this source snapshot; use retry_failed='all' after a source correction.
# DATE_IN_FUTURE is deliberately excluded: the date gate can open on a later day.
PERMANENT_FAILURES = frozenset({
    'SUMMARY_EMPTY',          # Consumers never refetch; the producer re-collects these once (rule_version 2).
    'CASE_OR_COURT_INVALID',  # The stored catalog lacks a usable case number/court.
    'LIST_DETAIL_MISMATCH',   # The source list and detail disagree on identity/date.
    'CONTROL_CHARACTER',
    'TITLE_MISSING',          # A required source title is absent, not a transport failure.
    'DATE_FORMAT_INVALID',    # A source date is malformed or not a calendar date.
    'TRIBUNAL_NUMBER_INVALID',  # The stored tribunal number is absent or malformed.
})
SCHEMA = 'precedent-summary-v2'
PREC_KINDS = {'대법원': {'detail', 'listing'}, '국세법령정보시스템': {'listing'}}
# 국세법령정보시스템 rows put the court into the number: '대법원-2025-두-34754',
# '대법원2026두31124', '서울행정법원2025구합55369', '부산고등법원(창원)-2015-누-10783'.
COURT_CASE = re.compile(r'(?P<court>[가-힣]+(?:법원|지원)(?:\([가-힣]+\))?)-?(?P<year>\d{2,4})-?(?P<code>[가-힣]+)-?(?P<serial>\d+)')
SAVE_EVERY_SECONDS = 60


# Other 국세법령정보시스템 spellings (rule_version 3, 584 rows failed on 2026-11-05): abbreviated courts
# ('서울고법-92-구-4309'), 고등법원 재판부 ('전주부-', '광주고등법원제주부-', '대전고등법원-청주-'), a trailing
# 선고일·사건명 ('…-가단-5506074(2025.5.13.)', '…가합-402000사해행위취소'), a split year ('-201-4재구합94'),
# masked courts ('○○지방법원') and a bare number with no court ('2023구합53621' → '법원 미기재').
# Used only when the strict form above fails, so every row accepted before keeps the same court/case_no.
NTS_COURT_ABBR = {'서울고법': '서울고등법원', '서울고등': '서울고등법원', '대구고법': '대구고등법원', '부산고법': '부산고등법원',
                  '부산고등': '부산고등법원', '광주고법': '광주고등법원', '대전고법': '대전고등법원', '수원고법': '수원고등법원',
                  '서울중앙지법': '서울중앙지방법원', '서울중앙지방': '서울중앙지방법원', '창원지법': '창원지방법원',
                  '대전지법': '대전지방법원', '수원지법': '수원지방법원',
                  '전주부': '광주고등법원(전주)', '제주부': '광주고등법원(제주)'}
# 고등법원 재판부는 정해진 고등법원에만 있다(다른 짝이면 만들지 않고 거부).
NTS_BRANCHES = {'전주': '광주고등법원', '제주': '광주고등법원', '창원': '부산고등법원', '청주': '대전고등법원',
                '춘천': '서울고등법원'}
# '전주부'·'제주부'만 쓴 표기는 고등법원 사건부호(누·구)일 때만 고등법원 재판부로 읽는다('나'는 지방법원 항소부도 쓴다).
NTS_BRANCH_ONLY_CODES = ('누', '재누', '구', '재구')
NTS_TAIL = re.compile(r'(?:\(\d{4}\.\d{1,2}\.\d{1,2}\.?\)|\((?:각)?병합\)|판결|호|[가-힣]*(?:취소|이의|등))$')
NTS_COURT = re.compile(r'[가-힣]+(?:법원|지원)(?:\([가-힣]+\))?|(?:[○◇△□]+|O+|A+)[가-힣]*지방법원')
# Year, case type, serial; only a merged list (',764', ',2013고합3') may follow the serial.
NTS_NUMBER = re.compile(r'(?P<year>\d{4}|\d{2})-?(?P<code>[가-힣]+)-?(?P<serial>\d+)(?:,.*)?')
NTS_NO_COURT = '법원 미기재'


def nts_court_case(raw, listed_court='', decided_year=None):
    """(court, case_no) for a non-standard 국세법령정보시스템 number, or None. Never guesses a court."""
    s = re.sub(r'\s', '', raw or '')
    for _ in range(4):
        s, n = NTS_TAIL.subn('', s)
        if not n:
            break
    s = re.sub(r'-(\d{3})-(\d)(?=재?[가-힣])', r'-\1\2', s)   # 201-4재구합94 → 2014재구합94
    s = re.sub(r'-(\d{2})-(\d{2})(?=[가-힣])', r'-\1\2', s)   # 20-24구합20131 → 2024구합20131
    m = re.fullmatch(r'(?P<court>[^\d]*?)-?(?P<rest>\d.*)', s)
    number = m and NTS_NUMBER.fullmatch(m['rest'])
    if not number:
        return None
    year = int(number['year']) + (1900 if len(number['year']) == 2 else 0)
    if not 1948 <= year <= int(decided_year or 9999) or int(number['serial']) < 1:
        return None
    court = re.sub(r'행정부$', '', m['court'].strip('-'))
    b = re.fullmatch(r'(?P<court>[가-힣]+고등법원)-?\(?(?P<b>[가-힣]+?|△+)(?:부)?\)?-?', court)
    if b and set(b['b']) == {'△'}:
        court = b['court']   # 재판부가 가려진 표기: 법원만 쓴다
    elif b:
        if NTS_BRANCHES.get(b['b']) != b['court']:
            return None
        court = f"{b['court']}({b['b']})"
    else:
        court = court.replace('-', '')
        if court in ('전주부', '제주부') and number['code'] not in NTS_BRANCH_ONLY_CODES:
            return None
        court = NTS_COURT_ABBR.get(court, court)
    if court and not NTS_COURT.fullmatch(court):
        return None
    listed_court = re.sub(r'\s', '', listed_court or '')
    if court and listed_court and listed_court != court:
        return None
    # Merged cases ('757,764(병합)') keep the first number; 0046 → 46.
    return court or listed_court or NTS_NO_COURT, number['year'] + number['code'] + str(int(number['serial']))


def members(raw):
    """Object members with original lexical JSON values, after strict decoding."""
    source = raw.decode('utf-8-sig')
    strict_json(raw)
    decoder, pos, result = json.JSONDecoder(), 0, {}
    def space(i):
        while i < len(source) and source[i].isspace():
            i += 1
        return i
    pos = space(pos)
    if source[pos] != '{':
        raise ValueError('OBJECT_REQUIRED')
    pos = space(pos + 1)
    while source[pos] != '}':
        start = pos
        key, end = decoder.raw_decode(source, pos)
        pos = space(end)
        if source[pos] != ':':
            raise ValueError('OBJECT_REQUIRED')
        pos = space(pos + 1)
        _, end = decoder.raw_decode(source, pos)
        result[key] = source[start:end].encode('utf-8')
        pos = space(end)
        if source[pos] == '}':
            break
        pos = space(pos + 1)
    return result


def summary_bytes(raw, target):
    """Find one summary object and preserve its allowed scalar value bytes."""
    doc = strict_json(raw)
    if not isinstance(doc, dict):
        raise ValueError('OBJECT_REQUIRED')
    if any(k in doc for k in ID_KEYS[target]):
        parts = members(raw)
        for k in FIELDS[target]:
            if isinstance(doc.get(k), (dict, list)):
                raise ValueError('NONSCALAR_SUMMARY_FIELD')
        return b'{' + b','.join(parts[k] for k in parts if k in FIELDS[target]) + b'}'
    candidates = []
    for key, value in doc.items():
        if isinstance(value, dict):
            # Locate the value span without reserializing its source bytes.
            part = members(raw)[key].decode('utf-8')
            _, end = json.JSONDecoder().raw_decode(part)
            child = part[end:].lstrip()[1:].lstrip().encode('utf-8')
            try:
                candidates.append(summary_bytes(child, target))
            except ValueError as exc:
                if str(exc) != 'SUMMARY_OBJECT_MISSING':
                    raise
    if len(candidates) != 1:
        raise ValueError('SUMMARY_OBJECT_MISSING')
    return candidates[0]


def identifier(row, target):
    values = {text(row, key) for key in ID_KEYS[target] if key in row}
    if len(values) != 1 or not all(re.fullmatch(r'[0-9]+', v) for v in values):
        raise ValueError('ID_INVALID')
    return values.pop()


def default_kind(row, target):
    """Decided from the list row only, so verify_cache can re-derive it."""
    if target == 'ntsCgmExpc':
        return 'listing'
    if target in ('ttSpecialDecc', 'decc'):
        return 'detail'
    kinds = PREC_KINDS.get(text(row, '데이터출처명'))
    return ('detail' if 'detail' in kinds else 'listing') if kinds else 'skipped'


def allowed_kinds(row, target):
    if target == 'ntsCgmExpc':
        return {'listing'}
    if target == 'decc':
        return {'detail'}
    if target == 'ttSpecialDecc':
        return {'detail', 'listing'}
    return PREC_KINDS.get(text(row, '데이터출처명'), {'skipped'})


def interpretation_url(row):
    """Return the public interpretation page, or '' when the row has no link."""
    link = text(row, '법령해석상세링크')
    if not link:
        return ''
    parts = urlsplit(urljoin('https://www.law.go.kr', link))
    query = parse_qs(parts.query, keep_blank_values=True)
    if parts.scheme not in ('http', 'https') or parts.fragment:
        raise ValueError('INTERPRETATION_URL_INVALID')
    if parts.netloc == 'taxlaw.nts.go.kr':
        doc = query.get('ntstDcmId', [''])
        if (parts.path != '/qt/USEQTA002P.do' or set(query) != {'ntstDcmId'}
                or len(doc) != 1 or not re.fullmatch(r'[0-9]{6,30}', doc[0])):
            raise ValueError('INTERPRETATION_URL_INVALID')
        return urlunsplit(('https', parts.netloc, parts.path, urlencode({'ntstDcmId': doc[0]}), ''))
    sid = identifier(row, 'ntsCgmExpc')
    keys = [k for k in ('expcSeq', 'ntsCgmExpcSeq', 'ID') if query.get(k) == [sid]]
    if (parts.netloc not in ('law.go.kr', 'www.law.go.kr')
            or not re.fullmatch(r'/LSW/[A-Za-z]+InfoP\.do', parts.path) or len(keys) != 1
            or any(k.lower() == 'oc' for k in query)):
        raise ValueError('INTERPRETATION_URL_INVALID')
    return urlunsplit(('https', parts.netloc, parts.path, urlencode({keys[0]: sid}), ''))


def catalog_rows(root, target):
    for key in (target,) + ROW_KEYS[target]:
        if key in root:
            return root[key]
    return []


def row_date(row, target):
    value = (text(row, '의결일자') if target in ('ttSpecialDecc', 'decc') else
             text(row, '선고일자') if target == 'prec' else text(row, '해석일자', '회신일자', '생산일자'))
    if not re.fullmatch(r'\d{8}|\d{4}\.\d{2}\.\d{2}\.?|\d{4}-\d{2}-\d{2}', value):
        raise ValueError('DATE_FORMAT_INVALID')
    day = re.sub(r'\D', '', value)
    try:
        check_date(day, 'summary')
    except ValueError:
        raise ValueError('DATE_FORMAT_INVALID') from None
    return day


def case_numbers(value):
    """Every case number in a (possibly merged) field, spacing and hyphens removed."""
    compact = re.sub(r'[\s-]', '', COURT_CASE.sub(lambda m: m['year'] + m['code'] + m['serial'], value or ''))
    return set(re.findall(r'\d{2,4}[가-힣]+\d+', compact))


def committee_url(row, sid):
    # Drop all query parameters except the verified source document identity.
    link = text(row, '행정심판례상세링크')
    parts = urlsplit(urljoin('https://www.law.go.kr', link))
    query = parse_qs(parts.query)
    if (parts.hostname not in ('law.go.kr', 'www.law.go.kr') or parts.username or parts.password
            or parts.scheme not in ('http', 'https') or parts.port not in (None, 80, 443)
            or parts.path != '/DRF/lawService.do' or query.get('target') != ['decc']
            or query.get('ID') != [sid]):
        raise ValueError('INTERPRETATION_URL_INVALID')
    return 'https://www.law.go.kr/DRF/lawService.do?' + urlencode({'target': 'decc', 'ID': sid, 'type': 'HTML'})


def committee_record(row, sid, day):
    if not all(text(row, k) for k in ('사건명', '사건번호', '재결청')):
        raise ValueError('TRIBUNAL_METADATA_MISSING')
    disposed = text(row, '처분일자')
    if disposed:
        disposed = re.sub(r'[.-]', '', disposed)
        check_date(disposed, 'disposed')
        disposed = f'{disposed[:4]}-{disposed[4:6]}-{disposed[6:]}'
    return dict(source='decc', id=sid, case_no=text(row, '사건번호'), committee=text(row, '재결청'),
                agency=text(row, '처분청'), date=day, decided=f'{day[:4]}-{day[4:6]}-{day[6:]}',
                disposed=disposed or None, title=text(row, '사건명'), holding='', order='', claim='',
                type_name=text(row, '재결구분명', '재결례유형명'), type_code=text(row, '재결구분코드', '재결례유형코드'),
                official_url=committee_url(row, sid))


def reject_nul(fields):
    if any(isinstance(value, str) and '\x00' in value for value in fields.values()):
        raise ValueError('CONTROL_CHARACTER')


def listed(row, target):
    """Entry-level checks of one list row (no request). Never decides the date gate."""
    reject_nul(row)
    sid, day = identifier(row, target), row_date(row, target)
    if target == 'decc':
        return committee_record(row, sid, day)
    if target == 'prec':
        number = re.sub(r'\s', '', text(row, '사건번호'))
        prefixed = COURT_CASE.fullmatch(number)
        if prefixed:
            court, case_no = prefixed['court'], prefixed['year'] + prefixed['code'] + prefixed['serial']
        elif text(row, '데이터출처명') == '국세법령정보시스템':
            parsed = nts_court_case(number, '', day[:4])
            if not parsed:
                raise ValueError('CASE_OR_COURT_INVALID')
            court, case_no = parsed
            if court == NTS_NO_COURT:
                supplied = re.sub(r'\s', '', text(row, '법원명'))
                if NTS_COURT.fullmatch(supplied):
                    court = supplied
        else:
            court, case_no = text(row, '법원명'), number
            if not court or not case_numbers(case_no):
                raise ValueError('CASE_OR_COURT_INVALID')
        title = page_text(text(row, '사건명').encode('utf-8'))
        if not title:
            raise ValueError('TITLE_MISSING')
        return dict(id=sid, case_no=case_no, court=court, date=day, title=title, issues='', holding='',
                    refs='', url=f'https://www.law.go.kr/LSW/precInfoP.do?precSeq={sid}')
    if target == 'ttSpecialDecc':
        number = re.sub(r'\s', '', text(row, '청구번호'))
        if not re.search(r'\d', number):
            raise ValueError('TRIBUNAL_NUMBER_INVALID')
        return dict(id=sid, number=number, date=day, decision_type=text(row, '재결례유형명', '재결구분명'),
                    tax_type=text(row, '세목'), title=page_text(text(row, '사건명').encode('utf-8')),
                    summary='', laws='', url='')
    number = text(row, '안건번호', '문서번호')
    if not number:
        raise ValueError('INTERPRETATION_NUMBER_MISSING')
    title = page_text(text(row, '안건명', '제목').encode('utf-8'))
    if not title:
        raise ValueError('TITLE_MISSING')
    return dict(id=sid, number=number, title=title, date=day,
                question=page_text(text(row, '질의요지', '질의내용').encode('utf-8')),
                answer=page_text(text(row, '회신', '회신내용', '답변요지').encode('utf-8')),
                laws=page_text(text(row, '관련법령').encode('utf-8')), url=interpretation_url(row))


def listing_bytes(row):
    return json.dumps(row, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def validated(row, summary, target, kind):
    """Rebuild the stored record from the list row and its stored summary.

    No date gate here: a decision listed with a future date is held back by collect()
    before any request, and a cache written later must stay valid on every later day.
    """
    reject_nul(summary)
    base = listed(row, target)
    if target == 'decc' and kind != 'detail':
        raise ValueError('CACHE_KIND_INVALID')
    if kind == 'listing':
        if summary != row:
            raise ValueError('LIST_DETAIL_MISMATCH')
        if target == 'ttSpecialDecc' and not base['title']:
            raise ValueError('TITLE_MISSING')
        return base
    if kind != 'detail' or target == 'ntsCgmExpc':
        raise ValueError('CACHE_KIND_INVALID')
    if identifier(summary, target) != base['id'] or row_date(summary, target) != base['date']:
        raise ValueError('LIST_DETAIL_MISMATCH')
    clean = lambda key: page_text(text(summary, key).encode('utf-8'))  # noqa: E731
    if target == 'decc':
        if any(not text(summary, k) or text(summary, k) != text(row, k) for k in ('사건명', '사건번호', '재결청')):
            raise ValueError('LIST_DETAIL_MISMATCH')
        for key in ('처분일자', '처분청'):
            if re.sub(r'[.-]', '', text(summary, key)) != re.sub(r'[.-]', '', text(row, key)):
                raise ValueError('LIST_DETAIL_MISMATCH')
        base.update(holding=clean('재결요지'), order=clean('주문'), claim=clean('청구취지'),
                    type_name=text(summary, '재결례유형명'), type_code=text(summary, '재결례유형코드'))
        if not base['holding'].strip():
            base['summary_status'] = 'EMPTY_AT_SOURCE'
        if 'summary_status' in summary and (summary['summary_status'] != 'EMPTY_AT_SOURCE' or base['holding'].strip()):
            raise ValueError('CACHE_SUMMARY_FIELDS_INVALID')
        return base
    if target == 'prec':
        # The id already proves identity; the number must still agree (merged cases by membership).
        # The detail's court name is abbreviated (창원지법), so the list's court is kept.
        if not case_numbers(text(summary, '사건번호')) & case_numbers(base['case_no']):
            raise ValueError('LIST_DETAIL_MISMATCH')
        base.update(title=clean('사건명') or base['title'], issues=clean('판시사항'),
                    holding=clean('판결요지'), refs=clean('참조조문'))
        if not (base['issues'].strip() or base['holding'].strip()):
            base['summary_status'] = 'EMPTY_AT_SOURCE'
        if 'summary_status' in summary and (summary['summary_status'] != 'EMPTY_AT_SOURCE'
                or base['issues'] or base['holding'] or summary.get('issues') != '' or summary.get('holding') != ''):
            raise ValueError('CACHE_SUMMARY_FIELDS_INVALID')
        return base
    # Recent decisions come without 사건명/재결요지 (probe 2026-10-29). 주문·이유 are never stored,
    # so such a decision is kept findable by number and date under an explicit placeholder title.
    base.update(title=clean('사건명') or base['title'] or f"{base['number']} 결정(사건명 미제공)",
                summary=clean('재결요지'), laws=clean('관련법령'),
                decision_type=text(summary, '재결례유형명') or base['decision_type'],
                tax_type=text(summary, '세목') or base['tax_type'])
    if not base['title']:
        raise ValueError('TITLE_MISSING')
    return base


def discard_unrecorded(out, manifest):
    """Remove files an interrupted run wrote before the manifest recorded them.

    Only collect() calls this: temporary files, catalog pages past a target's recorded
    pages, and summaries of documents that have no recorded sha256. Any other extra
    file still fails verify_cache with CACHE_INVENTORY_MISMATCH.
    """
    for folder in ('pages', 'summaries'):
        for tmp in (out / folder).rglob('*.tmp'):
            if tmp.is_file() and not tmp.is_symlink():
                tmp.unlink()
    for target, state in manifest.get('catalogs', {}).items():
        folder = out / 'pages' / target
        for page in folder.glob('*.json') if folder.is_dir() else ():
            match = re.fullmatch(r'inc-([1-9][0-9]*)-([1-9][0-9]*)', page.stem)
            rounds = state.get('increments', [])
            if (match and int(match[1]) <= len(rounds)
                    and int(match[2]) >= rounds[int(match[1])-1]['next_page'] and not page.is_symlink()):
                page.unlink()
            if page.stem.isdigit() and int(page.stem) >= state['next_page'] and not page.is_symlink():
                page.unlink()
    referenced = {e.get('path') for e in manifest.get('documents', [])}
    identities = {(e.get('target'), e.get('id')) for e in manifest.get('documents', [])}
    # Walk once, not once per ID (hundreds of thousands of files in production).
    for target in TARGETS:
        folder = out / 'summaries' / target
        if folder.is_symlink():
            raise ValueError('CACHE_PATH_INVALID')
        for file in folder.glob('*.json') if folder.exists() else ():
            match = re.fullmatch(r'([0-9]+)(?:-r[0-9a-f]{64})?\.json', file.name)
            if (match and (target, match[1]) in identities and
                    str(file.relative_to(out)) not in referenced and not file.is_symlink()):
                file.unlink()


def verify_cache(out, manifest, empty=None):
    """Check the entire inventory before any network request or SQL build."""
    if manifest.get('schema') != SCHEMA:
        raise ValueError('MANIFEST_SCHEMA_INVALID')
    budget = manifest.get('refresh_budget')
    if budget is not None and (not isinstance(budget, dict) or
            not re.fullmatch(r'[0-9]{8}', str(budget.get('date', ''))) or
            type(budget.get('attempts')) is not int or not 0 <= budget['attempts'] <= 500):
        raise ValueError('MANIFEST_SCHEMA_INVALID')
    declared = manifest.get('collection_targets', list(TARGETS))
    if not isinstance(declared, list) or not declared or len(set(declared)) != len(declared) or not set(declared) <= set(TARGETS):
        raise ValueError('MANIFEST_SCHEMA_INVALID')
    if set(manifest.get('catalogs', {})) - set(declared):
        raise ValueError('MANIFEST_SCHEMA_INVALID')
    partial = manifest.get('partial_targets')
    if partial is not None and (
            not isinstance(partial, list) or not partial or len(set(partial)) != len(partial)
            or not set(partial) < set(declared) or set(manifest.get('catalogs', {})) != set(partial)
            or any(d.get('target') not in partial for d in manifest.get('documents', []))):
        raise ValueError('MANIFEST_SCHEMA_INVALID')
    expected, seen = set(), set()
    for item in manifest.get('pages', []) + manifest.get('documents', []):
        if 'sha256' not in item:
            continue
        path = item['path']
        if not re.fullmatch(r'(?:pages/(?:prec|ntsCgmExpc|ttSpecialDecc|decc)/(?:inc-[1-9][0-9]*-)?[0-9]+|summaries/(?:prec|ntsCgmExpc|ttSpecialDecc|decc)/[0-9]+(?:-r[0-9a-f]{64})?)\.json', path) or path in expected:
            raise ValueError('CACHE_PATH_INVALID_OR_DUPLICATE')
        expected.add(path)
        file = out / path
        if file.is_symlink() or not file.resolve().is_relative_to(out.resolve()):
            raise ValueError('CACHE_PATH_INVALID')
        raw = file.read_bytes()
        if digest(raw) != item['sha256']:
            raise ValueError('CACHE_SHA_MISMATCH')
        if credential_markers(raw):
            raise ValueError('CREDENTIAL_MARKER')
        value = strict_json(raw)
        if path.startswith('summaries/') and (not isinstance(value, dict) or set(value) - set(FIELDS[item['target']])):
            raise ValueError('CACHE_SUMMARY_FIELDS_INVALID')
    actual = {str(p.relative_to(out)) for folder in ('pages', 'summaries')
              for p in (out / folder).rglob('*') if p.is_file()}
    if actual != expected:
        raise ValueError('CACHE_INVENTORY_MISMATCH')
    listed_rows, row_versions = {}, {}
    for target, state in manifest.get('catalogs', {}).items():
        rounds = [state] + state.get('increments', [])
        target_pages = [p for p in manifest.get('pages', []) if p['target'] == target]
        if any(type(p.get('round', 0)) is not int or not 0 <= p.get('round', 0) < len(rounds) for p in target_pages):
            raise ValueError('CACHE_CATALOG_PAGE_GAP')
        for number, snapshot in enumerate(rounds):
            pages = [p for p in target_pages if p.get('round', 0) == number]
            if [p['page'] for p in pages] != list(range(1, snapshot['next_page'])):
                raise ValueError('CACHE_CATALOG_PAGE_GAP')
            prior = set(listed_rows)
            round_seen = set()
            overlap = None
            streak = 0
            for page in pages:
                expected_path = (f"pages/{target}/inc-{number}-{page['page']}.json" if number
                                 else f"pages/{target}/{page['page']}.json")
                if page['path'] != expected_path:
                    raise ValueError('CACHE_PATH_INVALID')
                value = strict_json((out / page['path']).read_bytes())
                if value['totalCnt'] != snapshot['total']:
                    raise ValueError('CACHE_CATALOG_TOTAL_MISMATCH')
                keys = {(target, identifier(row, target)) for row in value['rows']}
                if len(keys) != len(value['rows']) or keys & round_seen:
                    raise ValueError('CACHE_ID_DUPLICATE_OR_MISMATCH')
                round_seen |= keys
                if len(round_seen) > snapshot['total'] or (len(round_seen) < snapshot['total'] and len(keys) != 100):
                    raise ValueError('CACHE_CATALOG_TOTAL_MISMATCH')
                if number:
                    streak = streak + 1 if keys <= prior else 0
                    if snapshot.get('overlap_rule') == 2:
                        overlap = page['page'] - streak + 1 if streak else None
                    elif keys <= prior and overlap is None:
                        overlap = page['page']
                for row in value['rows']:
                    key = (target, identifier(row, target))
                    row_versions.setdefault(key, []).append(row)
                    listed_rows.setdefault(key, row)  # older document snapshots stay immutable
            if number and snapshot.get('overlap_page') != overlap:
                raise ValueError('CACHE_CATALOG_TOTAL_MISMATCH')
            if snapshot['complete'] and not (len(round_seen) == snapshot['total'] or
                    (number and not snapshot.get('full_scan') and overlap is not None and snapshot['next_page'] == overlap + snapshot.get('overlap_limit', 2))):
                raise ValueError('CACHE_CATALOG_TOTAL_MISMATCH')
    for e in manifest.get('documents', []):
        if (type(e.get('attempts', 0)) is not int or e.get('attempts', 0) < 0
                or type(e.get('frozen', False)) is not bool):
            raise ValueError('MANIFEST_SCHEMA_INVALID')
        key = (e['target'], e['id'])
        if (key in seen or identifier(e['row'], e['target']) != e['id']
                or e['row'] not in row_versions.get(key, [])
                or ('refresh_row' in e and e['refresh_row'] not in row_versions.get(key, []))):
            raise ValueError('CACHE_ID_DUPLICATE_OR_MISMATCH')
        seen.add(key)
        if (e.get('kind') not in allowed_kinds(e['row'], e['target'])
                or (e['kind'] == 'skipped') != (e['status'] == 'SKIPPED')
                or (e['kind'] == 'skipped' and 'sha256' in e)
                or e['status'] not in ('PENDING', 'SUCCESS', 'FAILED', 'SKIPPED')):
            raise ValueError('CACHE_KIND_INVALID')
        if 'sha256' in e and e['path'] not in (f"summaries/{e['target']}/{e['id']}.json", f"summaries/{e['target']}/{e['id']}-r{e['sha256']}.json"):
            raise ValueError('CACHE_PATH_INVALID')
        if e['status'] == 'SUCCESS':
            result = validated(e['row'], strict_json((out / e['path']).read_bytes()), e['target'], e['kind'])
            if empty is not None and empty_tax_detail(e, result):
                empty.append(e)
    if set(listed_rows) != seen:
        raise ValueError('CACHE_CATALOG_DOCUMENT_MISMATCH')


def release_documents(documents):
    """Keep failed document metadata while excluding its unvalidated detail receipt."""
    return [entry if entry['status'] == 'SUCCESS' else
            {key: value for key, value in entry.items() if key not in ('path', 'sha256')}
            for entry in documents]


def documents_sha256(documents):
    h = hashlib.sha256()
    for entry in sorted(release_documents(documents), key=lambda e: (e['target'], e['id'])):
        fields = [entry.get(k) for k in ('target', 'id', 'kind', 'status', 'sha256', 'row')]
        h.update(json.dumps(fields, sort_keys=True, separators=(',', ':')).encode())
    return h.hexdigest()


def save_manifest(path, value):
    """Compact atomic write: the manifest holds every listed row (hundreds of MB)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_bytes(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
    tmp.replace(path)


def not_found(doc):
    """law.go.kr answers an unknown or not-yet-published ID with {'Law': '일치하는 … 없습니다 …'}."""
    return (isinstance(doc, dict) and len(doc) == 1 and isinstance(doc.get('Law'), str)
            and '없습니다' in doc['Law'])


def tax_first(entry):
    row = entry['row']
    return not (entry['target'] in ('ntsCgmExpc', 'ttSpecialDecc')
                or text(row, '데이터출처명') == '국세법령정보시스템' or tax_reasons({}, row))


def put_bytes(out, path, raw):
    file = out / path
    file.parent.mkdir(parents=True, exist_ok=True)
    tmp = file.with_suffix('.tmp')
    tmp.write_bytes(raw)
    tmp.replace(file)
    return digest(raw)


def count_catalogs(client, scope='all'):
    """Exactly one page per target (transport retries remain Client's policy).

    Only numeric counts and fixed statuses leave memory; no response bodies,
    snippets, links, authenticated URLs or credentials are written.
    """
    counts = {}
    for target in (TARGETS if scope == 'committee' else DEFAULT_TARGETS):
        try:
            doc, _ = client.get('lawSearch.do', dict(target=target, display=1, page=1))
            roots = [v for v in doc.values() if isinstance(v, dict) and 'totalCnt' in v]
            value = text(roots[0], 'totalCnt') if len(roots) == 1 else ''
            if not re.fullmatch(r'[0-9]+', value):
                raise ValueError('COUNT_INVALID')
            counts[target] = dict(status='SUCCESS', total=int(value))
        except Exception:
            counts[target] = dict(status='FAILED', reason='COUNT_REQUEST_OR_RESPONSE_FAILED')
    return dict(mode='count', counted_at=stamp(), counts=counts,
                status='COMPLETE' if all(counts[t]['status'] == 'SUCCESS' for t in counts) else 'INCOMPLETE')


class CollectionPaused(Exception):
    pass


def check_summary(client, raw):
    clean, _ = sanitized(strict_json(raw), getattr(client, 'credential', ''))
    if clean != strict_json(raw) or credential_markers(raw):
        raise ValueError('CREDENTIAL_BEARING_SUMMARY')


def store_entry(client, out, entry, date, check_budget=lambda: None, *, single=False):
    """Fetch (detail kind) or take (listing kind) one summary and write it; returns its bytes."""
    target, sid = entry['target'], entry['id']
    # Entry-level checks and the date gate cost no request.
    if listed(entry['row'], target)['date'] > date:
        raise ValueError('DATE_IN_FUTURE')
    if entry['kind'] == 'listing':
        raw = listing_bytes(entry['row'])
    else:
        check_budget()
        options = {'attempts': 1} if single else {}
        doc, raw = client.get('lawService.do', dict(target=target, ID=sid), original=True, **options)
        if target == 'decc' and not_found(doc):
            raise ValueError('DETAIL_NOT_FOUND')
        if not_found(doc):
            if not listed(entry['row'], target)['title']:
                raise ValueError('DETAIL_NOT_FOUND')
            entry['kind'] = 'listing'
            entry.setdefault('listing_since', date)
            entry['listing_checked'] = date
            raw = listing_bytes(entry['row'])
        else:
            raw = summary_bytes(raw, target)
    if target == 'prec' and entry['kind'] == 'detail':
        value = strict_json(raw)
        if not any(page_text(text(value, k).encode('utf-8')).strip() for k in ('판시사항', '판결요지')):
            # Preserve original allowed field bytes; append only local metadata.
            parts = members(raw)
            raw = b'{' + b','.join(v for k, v in parts.items() if k not in ('issues', 'holding', 'summary_status')) + b',"issues":"","holding":"","summary_status":"EMPTY_AT_SOURCE"}'
    if target == 'decc' and not page_text(text(strict_json(raw), '재결요지').encode('utf-8')).strip():
        parts = members(raw)
        raw = b'{' + b','.join(v for k, v in parts.items() if k != 'summary_status') + b',"summary_status":"EMPTY_AT_SOURCE"}'
    reject_nul(strict_json(raw))
    check_summary(client, raw)
    path = f'summaries/{target}/{sid}.json'
    entry.update(path=path, sha256=put_bytes(out, path, raw))
    return raw


TRANSIENT_RETRY_LIMIT = 500
MAX_TRANSIENT_ATTEMPTS = 3


def recover_transient(client, out, manifest, date, check_budget, checkpoint, limit, targets=DEFAULT_TARGETS):
    """One bounded durable queue per discovery round; failed cached bytes remain untouched."""
    inc = manifest['incremental']
    recovery = inc.get('recovery')
    if recovery is None:
        eligible = []
        for entry in manifest['documents']:
            if (entry['target'] not in targets or entry['status'] != 'FAILED' or entry.get('reason') in PERMANENT_FAILURES
                    or (targets == ('decc',) and 'refresh_row' in entry)
                    or entry.get('frozen') or entry.get('attempts', 0) >= MAX_TRANSIENT_ATTEMPTS):
                continue
            if entry.get('reason') == 'DATE_IN_FUTURE' and row_date(entry['row'], entry['target']) > date:
                continue
            eligible.append([entry['target'], entry['id']])
        recovery = dict(queue=eligible[:limit], cursor=0, successes=0, complete=False)
        inc['recovery'] = recovery
        checkpoint(force=True)
    indexed = {(e['target'], e['id']): e for e in manifest['documents']}
    while recovery['cursor'] < len(recovery['queue']):
        check_budget()
        entry = indexed[tuple(recovery['queue'][recovery['cursor']])]
        if (entry['status'] == 'FAILED' and entry['target'] in targets
                and not (targets == ('decc',) and 'refresh_row' in entry)):
            candidate = dict(entry)
            try:
                # Validate in isolation: a failed refresh must not overwrite the old cache.
                with tempfile.TemporaryDirectory() as folder:
                    raw = store_entry(client, Path(folder), candidate, date, check_budget)
                    result = validated(candidate['row'], strict_json(raw), candidate['target'], candidate['kind'])
                if empty_tax_detail(candidate, result):
                    candidate.update(empty_since=date, empty_checked=date)
                    candidate['empty_next'] = next_tax_check(candidate, datetime.strptime(date, '%Y%m%d'))
                candidate['sha256'] = put_bytes(out, candidate['path'], raw)
                candidate.update(status='SUCCESS')
                candidate.pop('reason', None)
                candidate.pop('frozen', None)
                entry.update(candidate)
                entry.pop('reason', None)
                entry.pop('frozen', None)
                recovery['successes'] += 1
                manifest['date'] = date
            except (CollectionPaused, DailyLedgerError):
                raise
            except Exception as exc:
                if str(exc) in BUDGET_REASONS:
                    raise CollectionPaused(DAILY_CALL_CAP if str(exc) == DAILY_CALL_CAP else 'TIME_BUDGET') from None
                entry['attempts'] = entry.get('attempts', 0) + 1
                if entry['attempts'] >= MAX_TRANSIENT_ATTEMPTS:
                    entry['frozen'] = True
        recovery['cursor'] += 1
        checkpoint(force=True)
    recovery['complete'] = True
    checkpoint(force=True)


def finish_reconciliation(out, manifest, date, targets):
    """Compare a completed full listing; preserve missing documents and queue changed metadata."""
    inc = manifest['incremental']
    report = {'date': date, 'catalogs': {}, 'changed': [], 'api_calls': inc.get('list_attempts', 0)}
    for target in targets:
        current = {}
        pages = [p for p in manifest['pages'] if p['target'] == target and p.get('round') == inc['round']]
        for p in pages:
            for row in strict_json((out / p['path']).read_bytes())['rows']:
                current[identifier(row, target)] = row
        old = {e['id']: e for e in manifest['documents'] if e['target'] == target and e.get('round', 0) < inc['round']}
        added = returned = 0
        for sid, entry in old.items():
            if sid in current:
                returned += entry.pop('absent_since', None) is not None
            elif 'absent_since' not in entry:
                entry['absent_since'] = date
                added += 1
        if dest := os.getenv('GITHUB_STEP_SUMMARY'):
            with open(dest, 'a', encoding='utf-8') as stream:
                print(f'{target} absent={len(old.keys() - current.keys())} added={added} returned={returned}', file=stream)
        changed = {sid for sid in current.keys() & old.keys() if current[sid] != old[sid]['row']}
        if target == 'decc' and len(changed) * 20 > len(old):
            report['mass_change'] = len(changed)
            if dest := os.getenv('GITHUB_STEP_SUMMARY'):
                with open(dest, 'a', encoding='utf-8') as stream:
                    print('DECC_MASS_CHANGE', len(changed), file=stream)
        else:
            for sid, entry in old.items():
                if sid not in current:
                    continue
                replacement = current[sid] if sid in changed else None
                if target == 'decc' and replacement != entry.get('refresh_row'):
                    entry.pop('refresh_failures', None)
                    entry.pop('refresh_error', None)
                if replacement is None:
                    entry.pop('refresh_row', None)
                else:
                    entry['refresh_row'] = replacement
        report['catalogs'][target] = {'new_missing': len(current.keys() - old.keys()),
            'disappeared': len(old.keys() - current.keys()), 'metadata_changed': len(changed),
            'list_calls': len(pages)}
    previous = manifest.get('reconciliation', {})
    for key in ('row_only', 'skipped_updated', 'unsupported'):
        if previous.get(key, {}).get('date') == date:
            report[key] = previous[key]
    manifest['reconciliation'] = report
    manifest['completeness'] = 'reconciled:' + date


def listing_due(entry, date):
    if (entry.get('status') != 'SUCCESS' or entry.get('kind') != 'listing'
            or default_kind(entry['row'], entry['target']) != 'detail'):
        return False
    if 'listing_since' not in entry:
        return True
    start = datetime.strptime(entry['listing_since'], '%Y%m%d')
    checked = datetime.strptime(entry['listing_checked'], '%Y%m%d')
    age = (datetime.strptime(date, '%Y%m%d') - start).days
    return any((checked - start).days < offset <= age for offset in (1, 3, 7, 14, 30))


def refresh_listing(client, out, entry, date):
    """Return whether the row was accepted. Keep a verified receipt on validation failure."""
    row = entry['refresh_row']
    if entry['status'] != 'PENDING':
        try:
            raw = listing_bytes(row)
            summary = strict_json(raw)
            if validated(row, summary, entry['target'], 'listing')['date'] > date:
                raise ValueError('DATE_IN_FUTURE')
            check_summary(client, raw)
        except ValueError as exc:
            code = str(exc) if str(exc) in ERROR_CODES else 'REFRESH_VALIDATION_OR_REQUEST_FAILED'
            if entry['status'] == 'SUCCESS':
                entry.update(refresh_error=code, refresh_attempt_date=date)
                return False
            entry['reason'] = code
        else:
            sha = digest(raw)
            path = f"summaries/{entry['target']}/{entry['id']}-r{sha}.json"
            put_bytes(out, path, raw)
            entry.update(path=path, sha256=sha, status='SUCCESS')
            entry.pop('reason', None)
    if entry['status'] != 'SUCCESS':
        entry.pop('path', None)
        entry.pop('sha256', None)
    entry.update(row=row, kind='listing')
    entry.pop('listing_since', None)
    entry.pop('listing_checked', None)
    return True


def refresh_local_rows(client, out, manifest, date, checkpoint):
    report = manifest.setdefault('reconciliation', {})
    obsolete = []
    pending = 0

    def flush():
        checkpoint(force=True)
        for path in obsolete:
            (out / path).unlink(missing_ok=True)
        obsolete.clear()

    for entry in manifest['documents']:
        if 'refresh_row' not in entry:
            continue
        row = entry['refresh_row']
        kind = default_kind(row, entry['target'])
        old_path = entry.get('path')
        if kind == 'skipped':
            if entry['kind'] == 'skipped':
                entry['row'] = row
                counter = 'skipped_updated'
            else:
                entry['refresh_error'] = 'REFRESH_SOURCE_UNSUPPORTED'
                counter = 'unsupported'
        elif kind == 'listing' and entry['kind'] == 'listing':
            if (entry['status'] == 'SUCCESS' and entry.get('refresh_error')
                    and entry.get('refresh_attempt_date') == date):
                continue
            counter = 'row_only' if refresh_listing(client, out, entry, date) else None
        else:
            continue

        if counter:
            entry.pop('refresh_row')
            entry.pop('refresh_attempt_date', None)
            if counter != 'unsupported':
                entry.pop('refresh_error', None)
            if report.get(counter, {}).get('date') != date:
                report[counter] = {'date': date, 'count': 0}
            report[counter]['count'] += 1
            if old_path and old_path != entry.get('path'):
                obsolete.append(old_path)
        pending += 1
        if pending == 2000:
            flush()
            pending = 0
    if pending:
        flush()


def refresh_changed(client, out, manifest, date, check_budget, checkpoint, limit):
    """A durable daily cap; a failed replacement leaves the previous verified summary intact."""
    ledger = manifest.setdefault('refresh_budget', {'date': date, 'attempts': 0})
    if ledger['date'] != date:
        ledger.update(date=date, attempts=0)
    refresh_local_rows(client, out, manifest, date, checkpoint)
    for entry in manifest['documents']:
        if entry.get('refresh_attempt_date') == date:
            continue
        if 'refresh_row' not in entry and not listing_due(entry, date):
            continue
        if ledger['attempts'] >= limit:
            break
        check_budget()
        ledger['attempts'] += 1
        entry['refresh_attempt_date'] = date
        checkpoint(force=True)  # Reserve before the request, including failed/interrupted requests.
        row = entry.get('refresh_row', entry['row'])
        candidate = dict(entry, row=row, kind=default_kind(row, entry['target']))
        calls_before = client.calls
        try:
            with tempfile.TemporaryDirectory() as stage:
                raw = store_entry(client, Path(stage), candidate, date, check_budget)
                if entry['kind'] == 'detail' and candidate['kind'] == 'listing':
                    raise ValueError('DETAIL_NOT_FOUND')
                validated(candidate['row'], strict_json(raw), candidate['target'], candidate['kind'])
            old_hash = entry.get('sha256')
            old_path = entry.get('path')
            new_hash = digest(raw)
            path = f"summaries/{entry['target']}/{entry['id']}-r{new_hash}.json"
            put_bytes(out, path, raw)
            entry.update(row=candidate['row'], kind=candidate['kind'], path=path, sha256=new_hash, status='SUCCESS')
            for key in ('listing_since', 'listing_checked'):
                if candidate['kind'] == 'listing' and key in candidate:
                    entry[key] = candidate[key]
                else:
                    entry.pop(key, None)
            for k in ('refresh_row', 'refresh_error', 'reason'):
                entry.pop(k, None)
            if new_hash != old_hash:
                manifest.setdefault('reconciliation', {}).setdefault('changed', []).append(
                    {'target': entry['target'], 'id': entry['id'], 'old_sha256': old_hash, 'sha256': new_hash, 'date': date})
            checkpoint(force=True)
            if old_path and old_path != path:
                (out / old_path).unlink(missing_ok=True)
        except (CollectionPaused, DailyLedgerError):
            raise
        except Exception as exc:
            if str(exc) in BUDGET_REASONS:
                if client.calls == calls_before:
                    entry.pop('refresh_attempt_date')
                    ledger['attempts'] -= 1
                raise CollectionPaused(DAILY_CALL_CAP if str(exc) == DAILY_CALL_CAP else 'TIME_BUDGET') from None
            entry['refresh_error'] = 'REFRESH_VALIDATION_OR_REQUEST_FAILED'
            checkpoint(force=True)


def empty_tax_detail(entry, value):
    return (entry['target'] == 'ttSpecialDecc' and entry['kind'] == 'detail'
            and value['title'].endswith('결정(사건명 미제공)') and not value['summary'])


def next_tax_check(entry, day):
    if 'empty_since' in entry:
        first = datetime.strptime(entry['empty_since'], '%Y%m%d')
        age = (day - first).days
        offset = next((n for n in (1, 3, 7, 14, 30) if n > age), None)
        if offset is None:
            offset = 30 + ((age - 30) // 90 + 1) * 90
        return (first + timedelta(days=offset)).strftime('%Y%m%d')
    return (day + timedelta(days=90)).strftime('%Y%m%d')


def optional_details(client, out, manifest, date, check_budget, checkpoint, entries, committee, limit):
    """Spend spare calls only. Reserve one attempt before each single-shot request."""
    day = datetime.strptime(date, '%Y%m%d')
    if committee:
        # Keep earlier queued rows on hold until a new full comparison clears the alarm.
        if manifest.get('reconciliation', {}).get('mass_change'):
            return
        entries = sorted((e for e in entries if 'refresh_row' in e),
                         key=lambda e: e['status'] == 'FAILED')
        limit = min(limit, precedent_daily_ceiling(day) // 10)
        key = 'refresh_budget'
    else:
        limit, key = 50, 'empty_budget'
    ledger = manifest.get(key, {})
    if ledger.get('date') != date:
        ledger = manifest[key] = dict(date=date, attempts=0)
    for entry in entries:
        if ledger['attempts'] >= limit:
            break
        if entry.get('refresh_attempt_date') == date:
            continue
        if committee:
            if entry['status'] not in ('SUCCESS', 'FAILED') or entry.get('refresh_failures', 0) >= 3:
                continue
        elif (entry['status'] != 'SUCCESS' or entry.get('empty_next', date) > date
              or entry.get('empty_checked') == date):
            continue
        row = entry.get('refresh_row', entry['row']) if committee else entry['row']
        candidate = dict(entry, row=row)
        before = client.calls
        marker = 'refresh_attempt_date' if committee else 'empty_checked'
        previous = entry.get(marker)

        def reserve():
            check_budget()
            daily = getattr(client, 'daily', None)
            if daily and daily.effective_limit(now().date()) - daily.report() <= 1:
                raise CollectionPaused(DAILY_CALL_CAP)
            ledger['attempts'] += 1
            entry[marker] = date
            checkpoint(force=True)

        try:
            with tempfile.TemporaryDirectory() as stage:
                raw = store_entry(client, Path(stage), candidate, date, reserve, single=True)
                if candidate['kind'] != 'detail':
                    raise ValueError('DETAIL_NOT_FOUND')
                value = validated(row, strict_json(raw), entry['target'], 'detail')
        except DailyLedgerError:
            raise
        except Exception as exc:
            if client.calls == before and entry.get(marker) == date:
                ledger['attempts'] -= 1
                entry.pop(marker)
                if previous:
                    entry[marker] = previous
            if isinstance(exc, CollectionPaused) or str(exc) in BUDGET_REASONS:
                break
            if committee:
                entry['refresh_error'] = 'REFRESH_VALIDATION_OR_REQUEST_FAILED'
                entry['refresh_failures'] = entry.get('refresh_failures', 0) + 1
            else:
                entry['empty_failures'] = entry.get('empty_failures', 0) + 1
                if entry['empty_failures'] >= 3:
                    entry.pop('empty_failures')
                    entry['empty_next'] = next_tax_check(entry, day)
            continue
        if not committee:
            entry.pop('empty_failures', None)
            if empty_tax_detail(candidate, value):
                entry['empty_next'] = next_tax_check(entry, day)
                continue
            ledger['filled'] = ledger.get('filled', 0) + 1
            for field in ('empty_since', 'empty_next', 'empty_checked'):
                entry.pop(field, None)
        old_path, old_hash = entry.get('path'), entry.get('sha256')
        sha = digest(raw)
        path = f"summaries/{entry['target']}/{entry['id']}-r{sha}.json"
        put_bytes(out, path, raw)
        entry.update(row=row, path=path, sha256=sha)
        if committee:
            ledger['updated'] = ledger.get('updated', 0) + 1
            entry['status'] = 'SUCCESS'
            for field in ('refresh_row', 'refresh_error', 'refresh_failures', 'reason', 'attempts', 'frozen'):
                entry.pop(field, None)
        elif sha != old_hash:
            manifest['date'] = date
            manifest.setdefault('reconciliation', {}).setdefault('changed', []).append(
                dict(target=entry['target'], id=entry['id'], old_sha256=old_hash, sha256=sha, date=date))
        checkpoint(force=True)
        if old_path and old_path != path:
            (out / old_path).unlink(missing_ok=True)
    if not committee and (dest := os.getenv('GITHUB_STEP_SUMMARY')):
        with open(dest, 'a', encoding='utf-8') as stream:
            print(f"조세심판 빈 상세 대상 {len(entries)} · 오늘 재조회 {ledger['attempts']} · 보완 {ledger.get('filled', 0)}", file=stream)


def reset_increment(out, m, target):
    catalogs = m['catalogs']
    inc = m['incremental']
    number = inc['round']
    path = out / 'manifest.json'

    def active(item):
        return item.get('target') == target and item.get('round') == number
    removed = [d for d in m.get('documents', []) if active(d)]
    # Details normally start only after every listing completes. Fail closed for
    # an unexpected mixed state: removing its pages would orphan cached details.
    if any('sha256' in d for d in removed):
        return None
    pages = [p for p in m.get('pages', []) if active(p)]
    m['pages'] = [p for p in m.get('pages', []) if not active(p)]
    m['documents'] = [d for d in m.get('documents', []) if not active(d)]
    previous = catalogs[target]['increments'][-1]
    catalogs[target]['increments'][-1] = {'next_page': 1, 'complete': False,
        **{k: previous[k] for k in ('overlap_rule', 'overlap_limit', 'full_scan') if k in previous}}
    inc['new_documents'] -= len(removed)
    inc['per_target'][target] -= len(removed)
    m.pop('stop_reason', None)
    # Commit the inventory first; collector crash recovery removes orphan pages.
    save_manifest(path, m)
    for page in pages:
        (out / page['path']).unlink(missing_ok=True)
    return target


def decc_history(out, manifest):
    """Return confirmed absences and the latest exhaustive round in verified pages."""
    catalog = manifest['catalogs']['decc']
    rounds = [catalog] + catalog.get('increments', [])
    pages = [[] for _ in rounds]
    for page in manifest['pages']:
        if page['target'] == 'decc':
            pages[page.get('round', 0)].append(page)
    present = set()
    for number in reversed(range(len(rounds))):
        ids = {identifier(row, 'decc') for page in pages[number]
               for row in strict_json((out / page['path']).read_bytes())['rows']}
        present.update(ids)
        if len(ids) == rounds[number].get('total'):
            known = {d['id'] for d in manifest['documents'] if d['target'] == 'decc'}
            return len(known - present), number
    return 0, None


def decc_budget(client, inc, pages, *, required):
    daily = getattr(client, 'daily', None)
    if daily is None:
        return True
    daily.reserve()  # Synchronize peer usage without charging or stopping for the whole scan.
    remaining = daily.effective_limit(now().date()) - daily.report()
    if pages + 100 <= remaining:
        return True
    if not required:
        return False
    inc.update(remaining_pages=pages, remaining_calls=remaining)
    raise CollectionPaused('FULL_LISTING_DEFERRED')


def collect(client, out, date, scope='all', stop=None, account=None, clock=time.monotonic,
            retry_failed='transient', skipped_failures=None, incremental=False, min_days=1, transient_limit=TRANSIENT_RETRY_LIMIT, targets=None, reconcile=False, overlap_limit=2, refresh_limit=500):
    """Resume one pass; report skipped permanent failures separately from the manifest.

    incremental opts the public producer into daily discovery; consumers keep it off.
    Base catalog totals remain immutable; increments hold each round's total and cursor.
    Producer discovery preserves FAILED entries; a bounded recovery queue follows each round.

    skipped_failures, when supplied, is a per-call reason/count dict, not an account
    callback or a completion result. 'all' refreshes failed details even if cached;
    'none' leaves every FAILED entry untouched. SUCCESS/SKIPPED always stay cached.
    """
    if type(overlap_limit) is not int or overlap_limit < 1 or type(refresh_limit) is not int or not 0 <= refresh_limit <= 500:
        raise ValueError("RECONCILE_ARGUMENT_INVALID")
    requested_retry = retry_failed
    if type(transient_limit) is not int or transient_limit < 0:
        raise ValueError('TRANSIENT_LIMIT_INVALID')
    if min_days < 1:
        raise ValueError('MIN_DAYS_INVALID')
    if retry_failed not in ('transient', 'all', 'none'):
        raise ValueError('RETRY_FAILED_INVALID')
    if skipped_failures is None:
        skipped_failures = {}
    skipped_failures.clear()
    if scope not in ('tax', 'all', 'committee'):
        raise ValueError('SCOPE_INVALID')
    out = Path(out)
    explicit_targets = targets is not None
    targets = tuple(targets) if explicit_targets else (TARGETS if scope == 'committee' else DEFAULT_TARGETS)
    if not targets or len(set(targets)) != len(targets) or not set(targets) <= set(TARGETS):
        raise ValueError('TARGETS_INVALID')
    if scope == 'committee' and not explicit_targets:
        # Finish ordinary sources first under the SAME caller budget and account.
        seen_accounts = set()
        original_account = account
        def once(entry, result):
            key = (entry['target'], entry['id'])
            if key not in seen_accounts and original_account:
                original_account(entry, result)
                seen_accounts.add(key)
        account = once if original_account else None
        prior = out / 'manifest.json'
        cached = strict_json(prior.read_bytes()) if prior.exists() else {}
        if not cached.get('partial_targets'):
            ok = collect(client, out, date, scope='all', stop=stop, account=account, clock=clock,
                         retry_failed=retry_failed, incremental=incremental, min_days=min_days, transient_limit=transient_limit)
            if not ok or (stop and stop()):
                return ok
    checkpoint = out / 'manifest.json'
    manifest = strict_json(checkpoint.read_bytes()) if checkpoint.exists() else {
        'schema': SCHEMA, 'date': date, 'pages': [], 'documents': [], 'catalogs': {}}
    if explicit_targets:
        if set(manifest['catalogs']) - set(targets):
            raise ValueError('TARGETS_CACHE_MISMATCH')
        manifest['collection_targets'] = list(targets)
    last = [clock()]
    def checkpoint_now(force=False):
        if force or clock() - last[0] >= SAVE_EVERY_SECONDS:
            save_manifest(checkpoint, manifest)
            last[0] = clock()
    try:
        if checkpoint.exists():
            discard_unrecorded(out, manifest)
        empty = []
        verify_cache(out, manifest, empty)
        manifest.pop('stop_reason', None)
        # Only the producer (incremental=True) re-collects old SUMMARY_EMPTY failures; a consumer keeps the
        # received collection as it is and waits for the next public release.
        if incremental and manifest.get('rule_version', 1) < 2:
            migrated = 0
            for entry in manifest['documents']:
                if entry['target'] == 'prec' and entry['status'] == 'FAILED' and entry.get('reason') == 'SUMMARY_EMPTY':
                    entry.update(status='PENDING')
                    for key in ('reason', 'sha256', 'path'):
                        entry.pop(key, None)
                    migrated += 1
            manifest.update(rule_version=2, summary_empty_migrated=migrated)
            if migrated:
                # Persist the reset first; crash recovery removes the old unrecorded files.
                checkpoint_now(force=True)
                discard_unrecorded(out, manifest)
        # rule_version 3: 국세법령정보시스템 numbers in other spellings are now read (nts_court_case);
        # their listing-only rows are re-validated once without any request.
        if incremental and manifest.get('rule_version', 1) == 2:
            reread = 0
            for entry in manifest['documents']:
                if (entry['target'] == 'prec' and entry['status'] == 'FAILED' and entry.get('reason') == 'CASE_OR_COURT_INVALID'
                        and entry.get('kind') == 'listing'):
                    entry.update(status='PENDING')
                    for key in ('reason', 'sha256', 'path'):
                        entry.pop(key, None)
                    reread += 1
            manifest.update(rule_version=3, court_case_reread=reread)
            if reread:
                checkpoint_now(force=True)
                discard_unrecorded(out, manifest)
        if manifest.get('summary_empty_migrated') and incremental and requested_retry != 'all':
            retry_failed = 'none'

        inc = manifest.get('incremental')
        ready = (set(manifest['catalogs']) == set(targets)
                 and all(c['complete'] for c in manifest['catalogs'].values())
                 and not any(e['status'] == 'PENDING' for e in manifest['documents']))
        last_date = manifest.get('last_catalog_date', manifest['date'])
        if (incremental and ready and (not inc or inc.get('complete'))
                and (not inc or inc.get('recovery', {}).get('complete', True))
                and (reconcile or (datetime.strptime(date, '%Y%m%d') - datetime.strptime(last_date, '%Y%m%d')).days >= min_days)):
            number = (inc['round'] if inc else 0) + 1
            inc = dict(round=number, full_scan=reconcile, new_documents=0, per_target={t: 0 for t in targets}, complete=False)
            manifest['incremental'] = inc
            manifest['date'] = date
            for c in manifest['catalogs'].values():
                c.setdefault('increments', []).append(dict(next_page=1, complete=False, overlap_rule=2, overlap_limit=overlap_limit, full_scan=reconcile))
            checkpoint_now(force=True)
        active_inc = bool(inc and not inc.get('complete'))
        if reconcile and (not active_inc or not inc.get('full_scan')):
            raise ValueError('RECONCILE_REQUIRES_FINISHED_BASE')
        if incremental and (inc or ready) and requested_retry != 'all':
            retry_failed = 'none'

        if account:
            for entry in manifest['documents']:
                if entry['status'] == 'SUCCESS' and entry['target'] in targets:
                    account(entry, validated(entry['row'], strict_json((out / entry['path']).read_bytes()),
                                             entry['target'], entry['kind']))
        def check_budget():
            reason = stop() if stop else None
            if reason:
                raise CollectionPaused(reason)
        read_catalog = False
        # A partial public export lists its catalogs in partial_targets; the rest are never paged here.
        for target in tuple([t for t in (manifest.get('partial_targets') or targets) if t in targets]):
            state = manifest['catalogs'].setdefault(target, {'next_page': 1, 'complete': False})
            if active_inc:
                state = state['increments'][-1]
            decc_round = active_inc and targets == ('decc',) and not inc.get('full_scan')
            if decc_round and not state['complete']:
                inc.pop('remaining_pages', None)
                inc.pop('remaining_calls', None)
                restart = state['next_page'] > 1 and state.get('started_on') != date
                if state.get('full_scan') and 'total' in state:
                    done = 0 if restart else state['next_page'] - 1
                    decc_budget(client, inc, (state['total'] + 99) // 100 - done, required=True)
                if restart:
                    if not reset_increment(out, manifest, target):
                        raise ValueError('CACHE_INVENTORY_MISMATCH')
                    state = manifest['catalogs'][target]['increments'][-1]
            prior = {e['id'] for e in manifest['documents'] if e['target'] == target and e.get('round', 0) < inc['round']} if active_inc else set()
            round_seen = {identifier(row, target) for p in manifest['pages'] if active_inc and p['target'] == target and p.get('round') == inc['round'] for row in strict_json((out / p['path']).read_bytes())['rows']}
            known = {e['id'] for e in manifest['documents'] if e['target'] == target}
            while not state['complete']:
                check_budget()
                page = state['next_page']
                calls_before = client.calls
                try:
                    doc, _ = client.get('lawSearch.do', dict(target=target, display=100, page=page))
                finally:
                    if active_inc:
                        inc['list_attempts'] = inc.get('list_attempts', 0) + client.calls - calls_before
                roots = [v for v in doc.values() if isinstance(v, dict) and 'totalCnt' in v]
                if len(roots) != 1:
                    raise ValueError('CATALOG_ROOT_INVALID')
                root = roots[0]
                read_catalog = True
                total = int(text(root, 'totalCnt'))
                if known and total * 2 < len(known):
                    raise ValueError('CATALOG_TOTAL_DROPPED')
                if total < 0 or state.get('total', total) != total:
                    raise ValueError('CATALOG_COUNT_CHANGED')
                raw_rows = catalog_rows(root, target)
                batch = records(raw_rows)
                if isinstance(raw_rows, list) and len(raw_rows) != len(batch):
                    raise ValueError('CATALOG_ROW_INVALID')
                rows = [{k: r[k] for k in FIELDS[target] if k in r} for r in batch]
                fresh = set()
                for row in rows:
                    if any(isinstance(v, (dict, list)) for v in row.values()):
                        raise ValueError('NONSCALAR_SUMMARY_FIELD')
                    # Catalog-time checks are id and duplicates only: one odd row must
                    # fail by itself later, never the whole catalog.
                    sid = identifier(row, target)
                    if sid in (round_seen if active_inc else known) or sid in fresh:
                        raise ValueError('CATALOG_DUPLICATE_ID')
                    fresh.add(sid)
                counted = len(round_seen) if active_inc else len(known)
                if counted + len(fresh) > total or (counted + len(fresh) < total and len(rows) != 100) or (not rows and total):
                    raise ValueError('CATALOG_INCOMPLETE')
                # Catalogs are sanitized projections. Detail values below retain
                # exact lexical source bytes; neither cache can contain full text.
                _, raw = sanitized({'rows': rows, 'totalCnt': total}, getattr(client, 'credential', ''))
                if credential_markers(raw):
                    raise ValueError('CREDENTIAL_MARKER')
                rows = strict_json(raw)['rows']  # Manifest and page share the sanitized projection.
                path = f"pages/{target}/inc-{inc['round']}-{page}.json" if active_inc else f'pages/{target}/{page}.json'
                sha = put_bytes(out, path, raw)
                manifest['pages'].append(dict(target=target, page=page, path=path, sha256=sha, **({'round': inc['round']} if active_inc else {})))
                for r in rows:
                    if identifier(r, target) in known:
                        continue
                    kind = default_kind(r, target)
                    entry = dict(target=target, id=identifier(r, target), row=r, kind=kind, status='PENDING')
                    if kind == 'skipped':
                        entry.update(status='SKIPPED', reason='SOURCE_NOT_COLLECTED')
                    if active_inc:
                        entry['round'] = inc['round']
                        inc['new_documents'] += 1
                        inc['per_target'][target] += 1
                    manifest['documents'].append(entry)
                known |= fresh
                round_seen |= fresh
                overlap_done = False
                if active_inc:
                    # Upgrade resumed legacy rounds only after their existing pages have verified.
                    if state.get('overlap_rule') != 2:
                        state.update(overlap_rule=2, overlap_limit=overlap_limit)
                    if fresh <= prior:
                        state.setdefault('overlap_page', page)
                    else:
                        state.pop('overlap_page', None)
                    overlap_done = (not state.get('full_scan') and 'overlap_page' in state
                                    and page - state['overlap_page'] + 1 >= state.get('overlap_limit', 2))
                seen_count = len(round_seen) if active_inc else len(known)
                state.update(total=total, next_page=page + 1, complete=seen_count == total)
                if decc_round and page == 1:
                    state['started_on'] = date
                if decc_round and overlap_done and not state['complete']:
                    missing, last_full = decc_history(out, manifest)
                    required = len(known) - missing != total
                    periodic = last_full is not None and inc['round'] - last_full >= 7
                    if required or periodic:
                        # Persist the mandatory scan even if the budget check pauses it.
                        state['full_scan'] = required
                        if decc_budget(client, inc, (total + 99) // 100 - page, required=required):
                            state['full_scan'] = True
                            overlap_done = False
                state['complete'] |= overlap_done
                checkpoint_now(force=state['complete'])
        if (active_inc and read_catalog) or 'last_catalog_date' not in manifest:
            manifest['last_catalog_date'] = date
        committee = targets == ('decc',)
        exhaustive = active_inc and committee and state['complete'] and len(round_seen) == state['total']
        if active_inc and (inc.get('full_scan') or exhaustive) and not inc.get('reconciled'):
            finish_reconciliation(out, manifest, date, targets)
            inc['reconciled'] = True
            checkpoint_now(force=True)
        if reconcile:
            return True  # Listing-only: PENDING/new and refresh queues are consumed next run.
        if incremental and not committee:
            refresh_changed(client, out, manifest, date, check_budget, checkpoint_now, refresh_limit)
        entries = [e for e in manifest['documents'] if e['target'] in targets]
        entries.sort(key=lambda e: e['target'] == 'decc')
        if scope == 'tax':
            entries = sorted(entries, key=tax_first)
        for entry in entries:
            target, sid = entry['target'], entry['id']
            if entry['status'] in ('SUCCESS', 'SKIPPED'):
                continue
            failed = entry['status'] == 'FAILED'
            permanent = failed and entry.get('reason') in PERMANENT_FAILURES
            if failed and (retry_failed == 'none' or (retry_failed == 'transient' and permanent)):
                if permanent:
                    reason = entry['reason']
                    skipped_failures[reason] = skipped_failures.get(reason, 0) + 1
                continue
            try:
                refresh = failed and retry_failed == 'all'
                raw = (store_entry(client, out, entry, date, check_budget)
                       if refresh or 'sha256' not in entry else (out / entry['path']).read_bytes())
                result = validated(entry['row'], strict_json(raw), target, entry['kind'])
                entry.update(status='SUCCESS')
                entry.pop('reason', None)
                if incremental and empty_tax_detail(entry, result):
                    entry.update(empty_since=date, empty_checked=date)
                    entry['empty_next'] = next_tax_check(entry, datetime.strptime(date, '%Y%m%d'))
                    empty.append(entry)
                if account:
                    account(entry, result)
            except (CollectionPaused, DailyLedgerError):
                raise
            except Exception as exc:
                # Fixed/allowlisted codes only: never transport exception strings.
                code = str(exc)
                reason = code if code in ERROR_CODES else 'DETAIL_VALIDATION_OR_REQUEST_FAILED'
                entry.update(status='FAILED', reason=reason)
                if reason in BUDGET_REASONS:
                    entry.update(status='PENDING')
                    entry.pop('reason', None)
                    if stop or reason == DAILY_CALL_CAP:
                        raise CollectionPaused(DAILY_CALL_CAP if reason == DAILY_CALL_CAP else 'TIME_BUDGET') from None
                    break
            checkpoint_now()
        if (manifest.get('summary_empty_migrated') and not manifest.get('summary_empty_completed_date')
                and not any(e['status'] == 'PENDING' for e in entries)):
            manifest['summary_empty_completed_date'] = date
            manifest['date'] = date
        if active_inc:
            manifest['date'] = date
            inc['complete'] = not any(e['status'] == 'PENDING' for e in entries)
        if (incremental and requested_retry == 'transient' and inc and inc.get('complete')
                and not any(e['status'] == 'PENDING' for e in entries)):
            recover_transient(client, out, manifest, date, check_budget, checkpoint_now, transient_limit, targets)
        if (incremental and (committee or 'ttSpecialDecc' in targets)
                and not any(e['status'] == 'PENDING' for e in entries)):
            optional_details(client, out, manifest, date, check_budget, checkpoint_now,
                             entries if committee else empty, committee, refresh_limit)
        manifest.update(status='COMPLETE' if all(e['status'] in ('SUCCESS', 'SKIPPED') for e in entries)
                        else 'INCOMPLETE', updated_at=stamp(), api_calls=client.calls)
        checkpoint_now(force=True)
        return manifest['status'] == 'COMPLETE'
    except DailyLedgerError:
        checkpoint_now(force=True)
        raise
    except Exception as exc:
        if isinstance(exc, CollectionPaused) or str(exc) == DAILY_CALL_CAP or (stop and str(exc) in BUDGET_REASONS):
            reason = str(exc) if isinstance(exc, CollectionPaused) or str(exc) == DAILY_CALL_CAP else 'TIME_BUDGET'
            manifest.update(status='INCOMPLETE', stop_reason=reason,
                            updated_at=stamp(), api_calls=client.calls)
            checkpoint_now(force=True)
            return not any(e['status'] == 'FAILED' for e in manifest['documents'])
        reason = str(exc) if str(exc) in ERROR_CODES else 'CATALOG_OR_CACHE_FAILED'
        # Keep finished work (the in-memory manifest only ever records files already written).
        if manifest['pages']:
            save_manifest(checkpoint, manifest)
        save(out / 'attempt.json', dict(status='FAILED', reason=reason, api_calls=client.calls))
        return False


FULLTEXT_TARGETS = {'prec'}
FULLTEXT_BUDGET_BYTES = 8_000_000_000
FULLTEXT_WARNING_BYTES = 21_600
FULLTEXT_MAX_SECONDS = 7200
FULLTEXT_RECHECK_DAYS = 180


def fulltext_object(row, raw, fetched_at, credential=''):
    """Keep source HTML; offsets are Unicode indices including boundary markup."""
    doc = strict_json(raw)
    detail = doc.get('PrecService', doc)
    base = validated(row, strict_json(summary_bytes(raw, 'prec')), 'prec', 'detail')
    body = detail.get('판례내용')
    if not isinstance(body, str) or not body.strip() or '\x00' in body:
        raise ValueError('FULLTEXT_MISSING')
    # Only authentication query values in links may change. Other source HTML is untouched.
    body = re.sub(r'(?i)((?:[?&]|&amp;)OC=)[^\s<>"\'&]*', r'\1[REDACTED]', body)
    bounds = [0] + [m.end() for m in re.finditer(r'(?i)<br\s*/?>|</p\s*>|\n', body)]
    if bounds[-1] != len(body):
        bounds.append(len(body))
    value = dict(id=base['id'], case_no=base['case_no'], court=base['court'], date=base['date'],
                 official_url=f"https://www.law.go.kr/LSW/precInfoP.do?precSeq={base['id']}",
                 fetched_at=fetched_at, body=body, body_sha256=digest(body.encode('utf-8')),
                 paragraphs=[[a, b] for a, b in zip(bounds, bounds[1:]) if a < b], transform_version='raw-1')
    encoded = json.dumps(value, ensure_ascii=False).encode('utf-8')
    if credential and credential.encode() in encoded:
        raise ValueError('CREDENTIAL_BEARING_FULLTEXT')
    return value


def fulltext_usage(manifest):
    """Logical latest+previous size, independent of ephemeral local bodies."""
    return sum(m.get('bytes', 0)+m.get('prev_bytes', 0) for m in manifest['documents'].values())


def store_fulltext(out, value, manifest, budget=FULLTEXT_BUDGET_BYTES, usage=None):
    sid = value['id']
    if not re.fullmatch(r'[0-9]+', sid) or not 0 < budget <= FULLTEXT_BUDGET_BYTES:
        raise ValueError('FULLTEXT_ARGUMENT_INVALID')
    old = manifest['documents'].get(sid, {})
    if old.get('release') and old.get('body_sha256') == value['body_sha256']:
        old.update(status='PUBLISHED', attempts=0)
        old.pop('reason', None)
        return False
    raw = json.dumps(value, ensure_ascii=False, indent=2).encode('utf-8')
    used = fulltext_usage(manifest) if usage is None else usage['bytes']
    # Previous generation is a reference to an immutable earlier delta, not a disk copy.
    prev_hash = old.get('body_sha256') if old.get('release') else None
    prev_bytes = old.get('bytes', 0) if prev_hash else 0
    new_used = used-old.get('bytes', 0)-old.get('prev_bytes', 0)+len(raw)+prev_bytes
    if new_used + len(raw) + 4096 > budget:
        raise CollectionPaused('FULLTEXT_BYTE_BUDGET')
    put_bytes(Path(out), f'prec/{sid}.json', raw)
    manifest['documents'][sid] = dict(body_sha256=value['body_sha256'], prev_body_sha256=prev_hash,
        bytes=len(raw), prev_bytes=prev_bytes, checked_date=manifest['date'], status='STAGED', release=None, attempts=0)
    if usage is not None:
        usage['bytes'] = new_used
    return True


def collect_fulltext(client_factory, summary_out, out, deadline, date, clock=time.monotonic,
                     max_seconds=FULLTEXT_MAX_SECONDS, budget=FULLTEXT_BUDGET_BYTES,
                     delta_out=None):
    from bblove_fulltext_delta import new_manifest, validate_manifest, gate, queue, delta_manifest
    if not 0 < max_seconds <= FULLTEXT_MAX_SECONDS or not 0 < budget <= FULLTEXT_BUDGET_BYTES:
        raise ValueError('FULLTEXT_ARGUMENT_INVALID')
    summary_out, out = Path(summary_out), Path(out)
    stage = Path(delta_out) if delta_out is not None else out.parent/'fulltext-delta'/'fulltext-delta'
    if summary_out.resolve() == out.resolve() or summary_out.resolve() in out.resolve().parents or stage.resolve() == out.resolve():
        raise ValueError('FULLTEXT_DIRECTORY_INVALID')
    source = strict_json((summary_out/'manifest.json').read_bytes()); verify_cache(summary_out, source)
    checkpoint = out/'fulltext-manifest.json'
    manifest = strict_json(checkpoint.read_bytes()) if checkpoint.exists() else new_manifest(date)
    if manifest.get('format_version') == 1:
        manifest = new_manifest(date)
    validate_manifest(manifest)
    # Only files actually present are checked. A manifest-only cache is the normal case.
    for path in (stage/'prec').glob('*.json'):
        value = strict_json(path.read_bytes())
        if value.get('id') != path.stem or digest(value['body'].encode()) != value.get('body_sha256'):
            raise ValueError('FULLTEXT_CACHE_INVALID')
    import shutil
    if stage.exists():
        shutil.rmtree(stage)
    replay = out / 'replay'
    if replay.exists():
        from bblove_fulltext_delta import verify_delta
        repair = verify_delta(replay)
        if (repair['previous_tag'], repair['sequence']) != (manifest['previous_tag'], manifest['sequence'] + 1):
            raise ValueError('FULLTEXT_RECOVERY_CHAIN')
        if fulltext_usage(manifest) > budget:
            raise ValueError('FULLTEXT_BYTE_BUDGET')
        manifest.update(date=date, status='PAUSED')
        save(checkpoint, manifest)
        repair['date'] = date
        save(replay / 'fulltext-delta-manifest.json', repair)
        stage.parent.mkdir(parents=True, exist_ok=True)
        replay.rename(stage)
        verify_delta(stage)
        return 'PAUSED'
    stage.mkdir(parents=True)
    manifest.update(date=date, status='COMPLETE')
    manifest.pop('stop_reason', None)
    deadline = min(deadline, clock()+max_seconds)
    usage = {'bytes': fulltext_usage(manifest)}
    eligible = [e for e in source['documents'] if e['target'] in FULLTEXT_TARGETS and e.get('kind') == 'detail' and e['status'] == 'SUCCESS']
    pending = queue(eligible, manifest, date)
    client, client_until = None, 0
    sizes = list(manifest.get('recent_bytes', []))[-100:]
    changed, withdrawn, total, excluded = [], [], 0, 0
    since_save, saved_at = 0, clock()
    try:
        for entry in pending:
            remaining = deadline-clock()
            if remaining < 35:
                raise CollectionPaused('TIME_BUDGET')
            if client is None or clock() >= client_until:
                client = client_factory(remaining); client_until = clock()+min(remaining,3400)-35
            sid = entry['id']; old = dict(manifest['documents'].get(sid, {}))
            total += 1
            try:
                _, raw = client.get('lawService.do', dict(target='prec',ID=sid), original=True)
                value = fulltext_object(entry['row'], raw, stamp())
                codes = gate(value, getattr(client,'credential',''))
                if codes:
                    excluded += 1
                    reason = ','.join(codes)
                    if old.get('release'):
                        withdrawn.append(dict(id=sid,reason=reason))
                    # No newly rejected body or text is retained in either manifest.
                    manifest['documents'][sid] = dict(old, status='EXCLUDED', checked_date=date, reason=reason,
                        attempts=0, bytes=old.get('bytes',0), prev_bytes=old.get('prev_bytes',0),
                        body_sha256=old.get('body_sha256'), prev_body_sha256=old.get('prev_body_sha256'), release=old.get('release'))
                else:
                    if store_fulltext(stage,value,manifest,budget,usage):
                        changed.append(sid)
                    manifest['documents'][sid]['checked_date'] = date
                    sizes = (sizes+[len(raw)])[-100:]
                    if len(sizes)==100 and sum(sizes)/100>FULLTEXT_WARNING_BYTES:
                        print('::warning title=Fulltext size::FULLTEXT_MOVING_AVERAGE_EXCEEDED')
            except (CollectionPaused, DailyLedgerError):
                raise
            except Exception as exc:
                if str(exc) in BUDGET_REASONS:
                    raise CollectionPaused(DAILY_CALL_CAP if str(exc) == DAILY_CALL_CAP else 'TIME_BUDGET') from None
                manifest['status']='INCOMPLETE'
                manifest['documents'][sid]=dict(old,status='FAILED',checked_date=date,attempts=old.get('attempts',0)+1,
                    reason='FULLTEXT_FETCH_OR_VALIDATION_FAILED', bytes=old.get('bytes',0),prev_bytes=old.get('prev_bytes',0),
                    body_sha256=old.get('body_sha256'),prev_body_sha256=old.get('prev_body_sha256'),release=old.get('release'))
            since_save += 1
            if since_save>=500 or clock()-saved_at>=60:
                manifest['recent_bytes']=sizes; save(checkpoint,manifest)
                since_save,saved_at=0,clock()
    except CollectionPaused as exc:
        manifest.update(status='PAUSED',stop_reason=str(exc))
    manifest['recent_bytes']=sizes
    delta=delta_manifest(manifest,changed,withdrawn,total,excluded)
    if delta['status']=='HALTED':
        manifest['status']='HALTED'
        print('::error::FULLTEXT_EXCLUSION_THRESHOLD')
    save(stage/'fulltext-delta-manifest.json',delta)
    save(checkpoint,manifest)
    return manifest['status']


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--out', type=Path, default=Path('release/precedent-collection'))
    ap.add_argument('--scope', choices=('tax', 'all', 'committee'), default='tax')
    ap.add_argument('--fulltext', action='store_true')
    ap.add_argument('--fulltext-max-seconds', type=float, default=7200)
    args = ap.parse_args()
    credential = os.environ.get('LAW_OC', '')
    if not credential:
        print('LAW_OC_NOT_AVAILABLE')
        return 1
    if args.fulltext and not 0 < args.fulltext_max_seconds <= FULLTEXT_MAX_SECONDS:
        print('FULLTEXT_ARGUMENT_INVALID')
        return 1
    deadline = time.monotonic() + (15600 if args.fulltext else 18000)
    try:
        daily = collector_daily_calls(args.out, 'prec', precedent_daily_ceiling, 'PRECEDENT_DAILY_CALLS')
        ok = collect(Client(credential, daily=daily), args.out, today(), args.scope)
    except (DailyLedgerError, ValueError):
        print('PRECEDENT_COLLECTION_SETUP_OR_LEDGER_FAILED')
        return 1
    if args.fulltext and ok and not daily.stopped:
        try:
            remaining = min(args.fulltext_max_seconds, deadline-time.monotonic()-1800)
            if remaining > 35:
                collect_fulltext(lambda seconds: Client(credential, seconds=seconds, daily=daily), args.out,
                                 Path('auto/fulltext-collection'), deadline-1800, today(),
                                 max_seconds=remaining, budget=int(os.environ.get('FULLTEXT_BUDGET_BYTES', '8000000000')))
        except DailyLedgerError:
            print('PRECEDENT_COLLECTION_LEDGER_FAILED')
            return 1
        except Exception:
            print('::warning::FULLTEXT_COLLECTION_FAILED')
    try:
        finish_daily_calls(daily)
    except DailyLedgerError:
        print('PRECEDENT_COLLECTION_LEDGER_FAILED')
        return 1
    print('COLLECTION_COMPLETE' if ok and not daily.stopped else 'COLLECTION_INCOMPLETE')
    return 0 if ok or daily.stopped else 1


if __name__ == '__main__':
    raise SystemExit(main())
