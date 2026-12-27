"""Bounded, resumable tax administrative-rule collection and offline assets.

The guide documents fields, not the JSON envelope. Unknown envelopes/content
fail closed. Nothing in this module contacts DRF except the collect command.
"""
import argparse
from collections import Counter, defaultdict
from copy import deepcopy
from datetime import datetime
import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import traceback
import unicodedata

from bblove_law_all import (REUSE_WINDOW, write_raw, BUDGET_REASONS, DAILY_CALL_CAP, Client, DailyLedgerError,
                            collection_complete, collector_daily_calls, finish_daily_calls,
                            partial_collection_outcome, report_collection_exit, safe_reason,
                            save, stamp, today, write_outputs)
from bblove_quality import credential_markers
from bblove_storage import strict_json
from bblove_tax_p2_collect import PilotBlocked
from bblove_v107_pilot import check_date, sanitized, text

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from build_mcp_assets_official import encode, iso, META_LIMIT

ADMRUL_DAILY_LIMIT = 300
LAST_COMPLETE_COUNT = 'last-complete-count.json'
ADMRUL_DOCUMENT_FAILURES = {
    'ADMRUL_ATTACHMENT_SHAPE', 'ADMRUL_BODY_MISSING', 'ADMRUL_BODY_SHAPE',
    'ADMRUL_DUPLICATE_ARTICLE', 'ADMRUL_ID_INVALID', 'ADMRUL_METADATA_MISSING',
    'ADMRUL_NOT_CURRENT', 'ADMRUL_ORG_CODE_MISMATCH', 'ADMRUL_EXTRA_ORG_CODE_INVALID',
}


def admrul_daily_ceiling(day):
    return ADMRUL_DAILY_LIMIT


ORG = {'국세청': '1210000', '재정경제부': '1053000'}
# 기획재정부 was renamed 재정경제부 (정부조직법 제29조·제30조, 개정 2025.10.1). Rules issued
# before the rename may still carry the former name.
FORMER = {'기획재정부': '재정경제부'}


def current_org(name):
    return FORMER.get(name, name)


def public_names(names):
    """Ministry names only (Hangul, short) for progress reports; nothing else is echoed."""
    return sorted(n for n in set(names) if re.fullmatch(r'[가-힣]{2,20}', n))[:20]
KINDS = {'훈령', '예규', '고시'}
# Kinds a listed title (scripts/admrul_extra.json) may have: KINDS and '세칙' (금융감독원세칙), the only other kind
# the listed titles have (2026-12-14 Release). Closed: 지침·규정·공고 stay OUTSIDE_KINDS.
EXTRA_KINDS = KINDS | {'세칙'}
# Former ministry names a listed title's kind may still start with, by current 소관부처명. Kind prefixes only:
# FORMER (ministry scope) is unchanged. 금융감독원 kept its name.
EXTRA_KIND_FORMER = {'재정경제부': ('기획재정부',), '국가데이터처': ('통계청',), '산업통상부': ('산업통상자원부',)}
KIND_ALIASES = {
    ('국세청', '국세청훈령'): '훈령',
    ('국세청', '국세청예규'): '예규',
    ('국세청', '국세청고시'): '고시',
    ('재정경제부', '재정경제부훈령'): '훈령',
    ('재정경제부', '재정경제부예규'): '예규',
    ('재정경제부', '재정경제부고시'): '고시',
    ('재정경제부', '기획재정부훈령'): '훈령',
    ('재정경제부', '기획재정부예규'): '예규',
    ('재정경제부', '기획재정부고시'): '고시',
}
KEYWORDS = ('세', '조세', '국세', '조사', '징수', '체납', '부가', '소득', '법인', '상속', '증여',
            # Tax rules of 재정경제부 whose titles carry none of the words above. Short
            # words are avoided ('인지' would also match '확인지침').
            '정보교환', '성실신고', '수입인지', '손금')
# '세' inside 시행세칙·세부·세계·세입·세출 is not a tax word; removed before the
# KEYWORDS check only (세부담 stays). Closed list, longest first.
NOT_TAX_WORDS = re.compile(r'시행세칙|세칙|세부(?!담)|세계|세입|세출')
# Every 훈령·예규·고시 of this ministry is tax administration; titles are not filtered.
ALL_TITLES = '국세청'
POLICY = 'tax-admrul-v1-no-customs'
# Scope edition, added to manifest and index. POLICY is unchanged so caches and
# readers keep working; verify accepts any value or none (older assets).
SCOPE = 'nts-all+mofe-keywords-3+extra-list-2'
EXTRA_LIST = Path(__file__).resolve().parents[1] / 'scripts/admrul_extra.json'
EXTRA_LIST_INVALID = 'ADMRUL_EXTRA_LIST_INVALID'
EXTRA_ROW_INVALID = 'ADMRUL_EXTRA_ROW_INVALID'
EXTRA_NOT_FOUND = 'ADMRUL_EXTRA_NOT_FOUND'
EXTRA_AMBIGUOUS = 'ADMRUL_EXTRA_AMBIGUOUS'
FILE_LIMIT = 8 * 1024 * 1024
NOTICE = '법원·납세자를 직접 구속하지 않을 수 있음'
NOT_YET_EFFECTIVE = 'NOT_YET_EFFECTIVE'
# Set only on the not-yet-effective row of an accepted pair; the in-force row is untouched
# so its manifest row still equals the previous one and its original is reused.
CURRENT_EDITION = 'current_edition_mst'
DUPLICATE_KINDS = ('more_than_two', 'same_serial', 'cross_org', 'pending_pending',
                   'effective_effective', 'pending_effective_mismatch')


class CatalogDuplicate(ValueError):
    """ADMRUL_DUPLICATE_ID with counts only (kinds, ID count, same_org/same_title per kind)."""

    def __init__(self, details):
        super().__init__('ADMRUL_DUPLICATE_ID')
        self.details = details


def load_extra_titles(*, required=False):
    try:
        data = strict_json(EXTRA_LIST.read_bytes())
    except FileNotFoundError:
        if not required:
            return ()
        raise ValueError(EXTRA_LIST_INVALID) from None
    except (OSError, ValueError, RecursionError):
        raise ValueError(EXTRA_LIST_INVALID) from None
    if (not isinstance(data, dict) or set(data) != {'source', 'items'}
            or not isinstance(data['source'], str) or not data['source'].strip()
            or not isinstance(data['items'], list) or not data['items']):
        raise ValueError(EXTRA_LIST_INVALID)
    titles = {}
    for item in data['items']:
        if (not isinstance(item, dict) or set(item) != {'title', 'linked', 'why'}
                or not isinstance(item['title'], str) or not item['title'].strip()
                or item['title'] in titles or not isinstance(item['why'], str) or not item['why'].strip()
                or not isinstance(item['linked'], list) or not item['linked']
                or any(not isinstance(name, str) or not name.strip() for name in item['linked'])):
            raise ValueError(EXTRA_LIST_INVALID)
        titles[item['title']] = None
    return tuple(titles)


def duplicate_kind(group, extra_titles=()):
    """None for the one accepted pair: in force + not yet effective edition of one rule."""
    if len(group) > 2:
        return 'more_than_two'
    a, b = group
    if a['행정규칙일련번호'] == b['행정규칙일련번호']:
        return 'same_serial'
    if a['요청부처'] != b['요청부처']:
        return 'cross_org'
    pending = bool(a.get(NOT_YET_EFFECTIVE)) + bool(b.get(NOT_YET_EFFECTIVE))
    if pending == 2:
        return 'pending_pending'
    if pending == 0:
        # No rule picks one of two in-force editions; that needs a design decision.
        return 'effective_effective'
    if a['소관부처명'] != b['소관부처명']:
        return 'pending_effective_mismatch'
    if (a['행정규칙종류'] != b['행정규칙종류']
            and not (exclusion(a, extra_titles) and exclusion(b, extra_titles))):
        return 'pending_effective_mismatch'
    return None


def check_duplicates(rows, extra_titles=()):
    """Judge repeated 행정규칙IDs after all pages for a selection were read."""
    groups = {}
    for row in rows:
        groups.setdefault(row['행정규칙ID'], []).append(row)
    repeated = {i: g for i, g in groups.items() if len(g) > 1}
    kinds = {i: duplicate_kind(g, extra_titles) for i, g in repeated.items()}
    bad = {i: k for i, k in kinds.items() if k}
    if bad:
        detail = {}
        for i, kind in bad.items():
            group = repeated[i]
            item = detail.setdefault(kind, {'ids': 0, 'same_org': 0, 'same_title': 0})
            item['ids'] += 1
            item['same_org'] += len({r['소관부처명'] for r in group}) == 1
            item['same_title'] += len({r['행정규칙명'] for r in group}) == 1
        raise CatalogDuplicate({'duplicate_kind': sorted(detail), 'duplicate_ids': len(bad),
                                'duplicate_detail': detail})
    for group in repeated.values():
        pending, current = sorted(group, key=lambda r: not r.get(NOT_YET_EFFECTIVE))
        pending[CURRENT_EDITION] = current['행정규칙일련번호']


def safe_raw(raw, credential=''):
    doc = strict_json(raw)
    clean, _ = sanitized(doc, credential)
    if clean != doc or credential_markers(raw):
        raise ValueError('CREDENTIAL_BEARING_ORIGINAL_NOT_PERSISTED')
    return doc


def extra_kind(received, org):
    """A listed title's kind: the received value less one prefix (none, the current 소관부처명 or one of its
    EXTRA_KIND_FORMER names) when the rest is in EXTRA_KINDS; else None. Exact match includes whitespace."""
    if not isinstance(received, str):
        return None
    for prefix in ('', org, *EXTRA_KIND_FORMER.get(org, ())):
        if received.startswith(prefix) and received[len(prefix):] in EXTRA_KINDS:
            return received[len(prefix):]
    return None


def metadata(row, extra_titles=()):
    names = ('행정규칙ID', '행정규칙일련번호', '행정규칙명', '행정규칙종류', '소관부처명', '발령일자', '시행일자')
    if not isinstance(row, dict) or any(not text(row, n) for n in names):
        raise ValueError('ADMRUL_METADATA_MISSING')
    result = {n: text(row, n) for n in names}
    received_kind = row['행정규칙종류']
    org = current_org(result['소관부처명'])
    if result['행정규칙명'] in extra_titles:
        # Anything else keeps the received value, so exclusion() gives OUTSIDE_KINDS.
        kind = extra_kind(received_kind, org)
        result['행정규칙종류'] = received_kind if kind is None else kind
    elif isinstance(received_kind, str):
        alias = (org, received_kind)
        result['행정규칙종류'] = KIND_ALIASES.get(alias, result['행정규칙종류'])
    for n in names[:2]:
        if not re.fullmatch(r'[0-9]{1,20}', result[n]):
            raise ValueError('ADMRUL_ID_INVALID')
    return result


def checked_row(row, date, extra_titles=()):
    """Publication gate (details, build, verify): a not-yet-effective rule always fails."""
    result = metadata(row, extra_titles)
    check_date(result['발령일자'], 'admrul publication', date)
    check_date(result['시행일자'], 'admrul effective', date)
    return result


def catalog_row(row, date, extra_titles=()):
    """List-row check. Returns (row, not_yet_effective).

    Only the list tolerates a future 시행일자: the row is reported and excluded,
    its body is never requested, and checked_row still blocks it everywhere else.
    """
    result = metadata(row, extra_titles)
    for n in ('발령일자', '시행일자'):
        try:
            check_date(result[n], 'admrul catalog')
        except ValueError:
            raise ValueError('ADMRUL_DATE_INVALID') from None
    # Valid YYYYMMDD strings order like dates.
    if result['발령일자'] > date:
        raise ValueError('ADMRUL_PUBLICATION_FUTURE')
    return result, result['시행일자'] > date


def exclusion(row, extra_titles=()):
    """Scope from 소관부처명·종류·제목 only, so list rows, details, build and verify agree."""
    org = current_org(row['소관부처명'])
    title = row['행정규칙명']
    if title in extra_titles:
        return None if row['행정규칙종류'] in EXTRA_KINDS else 'OUTSIDE_KINDS'
    if org not in ORG:
        return 'OUTSIDE_ORGANIZATIONS'
    if row['행정규칙종류'] not in KINDS:
        return 'OUTSIDE_KINDS'
    if org == ALL_TITLES:
        return None
    # Domestic tax administration, not customs/trade remedies; a title naming
    # 국세 as well (e.g. 국세 및 관세 해석 지침) stays in scope. '국세청' alone does not.
    if '관세' in title and '국세' not in title.replace('국세청', ' '):
        return 'CUSTOMS_EXCLUDED'
    # A space keeps removed words from joining their neighbours into a new keyword.
    words = NOT_TAX_WORDS.sub(' ', title)
    if not any(k in words for k in KEYWORDS):
        return 'NO_TAX_KEYWORD'
    return None


def org_label(value):
    return value if isinstance(value, str) and re.fullmatch(r'[가-힣]{2,20}', value) else '기타'


def kind_label(value):
    if not isinstance(value, str):
        return '그 밖'
    if re.fullmatch(r'[가-힣]{1,15}', value):
        return value
    if re.fullmatch(r'[0-9]+', value):
        return '숫자'
    if re.fullmatch(r'[A-Za-z0-9]+', value):
        return '영문숫자'
    if re.fullmatch(r'[가-힣]+(?:\s+[가-힣]+)+', value):
        return '빈칸 든 한글'
    if re.fullmatch(r'[가-힣]{16,}', value):
        return '한글 16자 이상'
    return '그 밖'


def selected_row(row, org, date, extra_titles):
    item, pending = catalog_row(row, date, extra_titles)
    item['요청부처'] = org
    if pending:
        item[NOT_YET_EFFECTIVE] = True
        item['현행연혁구분'] = text(row, '현행연혁구분')
    elif text(row, '현행연혁구분') not in {'현행', '1'}:
        raise ValueError('ADMRUL_NOT_CURRENT')
    return item


def parse_page(doc, org, page, date, kind_counts=None, extra_titles=()):
    root = doc.get('AdmRulSearch') if isinstance(doc, dict) else None
    if not isinstance(root, dict) or not re.fullmatch(r'\d+', text(root, 'totalCnt')):
        raise ValueError('ADMRUL_CATALOG_SHAPE')
    count = int(text(root, 'totalCnt'))
    if count > 10000 or text(root, 'page') != str(page):
        raise ValueError('ADMRUL_CATALOG_COUNT_OR_PAGE')
    value = root.get('admrul', [])
    rows = [value] if isinstance(value, dict) else value
    if not isinstance(rows, list) or len(rows) > 100 or (count and not rows):
        raise ValueError('ADMRUL_CATALOG_ROWS')
    checked = []
    for r in rows:
        if kind_counts is not None and isinstance(r, dict):
            observed = kind_counts['kinds_observed'][org_label(r.get('소관부처명'))]
            observed[kind_label(r.get('행정규칙종류'))] += 1
        # The org filter can return sub-agencies. Keep them for exclusion and
        # bind the detail to the requested org code when validating the original.
        item = selected_row(r, org, date, extra_titles)
        if kind_counts is not None:
            original, normalized = text(r, '행정규칙종류'), item['행정규칙종류']
            if original != normalized:
                kind_counts['kinds_mapped'][f'{kind_label(original)}→{normalized}'] += 1
        checked.append(item)
    return checked, count


def extra_path(title):
    return 'catalog/extra/' + hashlib.sha256(title.encode('utf-8')).hexdigest()[:16] + '.json'


def parse_extra_page(doc, title, date, kinds=None):
    root = doc.get('AdmRulSearch') if isinstance(doc, dict) else None
    count = text(root, 'totalCnt')
    if not re.fullmatch(r'[0-9]{1,3}', count) or int(count) > 100:
        raise ValueError(EXTRA_ROW_INVALID)
    value = root.get('admrul', [])
    rows = [value] if isinstance(value, dict) else value
    if not isinstance(rows, list) or len(rows) > 100:
        raise ValueError(EXTRA_ROW_INVALID)
    selected = []
    for row in rows:
        if not isinstance(row, dict) or row.get('행정규칙명') != title:
            continue
        org, kind = text(row, '소관부처명'), text(row, '행정규칙종류')
        if kinds is not None:
            kind_name = kind if re.fullmatch(r'[가-힣 ,·]{1,80}', kind) else kind_label(kind)
            kinds[org_label(org)][kind_name] += 1
        selected.append(selected_row(row, org, date, (title,)))
    return selected


def read_catalog_page(out, path, receipt):
    target = out / path
    raw = target.read_bytes() if target.is_file() else b''
    return raw if receipt.get('sha256') == hashlib.sha256(raw).hexdigest() else None


def collect_extra_catalog(client, out, date, cached, persist, rows, titles, progress, extra_editions):
    org_ids = {row['행정규칙ID'] for row in rows}
    accepted_ids = set(org_ids)
    failures = Counter()
    for title in titles:
        path = extra_path(title)
        old = cached.get(path, {})
        raw = read_catalog_page(out, path, old) if old.get('title') == title else None
        selected = False
        try:
            if raw is None:
                try:
                    doc, _ = client.get('lawSearch.do', {'target': 'admrul', 'nw': '1', 'search': 1,
                                                        'query': title, 'display': 100, 'page': 1})
                except PilotBlocked as exc:
                    if str(exc) in {'NON_JSON_OR_ERROR_PAGE', 'JSON_OBJECT_REQUIRED'}:
                        raise ValueError(EXTRA_ROW_INVALID) from None
                    raise
                clean, _ = sanitized(doc, getattr(client, 'credential', ''))
                raw = encode(clean)
            batch = parse_extra_page(safe_raw(raw, getattr(client, 'credential', '')),
                                     title, date, progress['extra_kinds'])
            ids = {row['행정규칙ID'] for row in batch}
            if not ids:
                raise ValueError(EXTRA_NOT_FOUND)
            if len(ids) > 1:
                raise ValueError(EXTRA_AMBIGUOUS)
            check_duplicates(batch, (title,))
            rid = next(iter(ids))
            if rid in org_ids:
                progress['extra_already_in_scope'] += 1
            else:
                if rid in accepted_ids:
                    raise ValueError(EXTRA_AMBIGUOUS)
                rows.extend(batch)
                accepted_ids.add(rid)
                extra_editions.update(edition_key(row) for row in batch)
                selected = True
            progress['extra_found'] += 1
        except PilotBlocked:
            raise
        except (ValueError, RecursionError) as exc:
            reason = str(exc)
            if reason == EXTRA_NOT_FOUND:
                progress['extra_not_found'].append(title)
            elif reason == EXTRA_AMBIGUOUS:
                progress['extra_ambiguous'].append(title)
            else:
                reason = EXTRA_ROW_INVALID
                progress['extra_row_invalid'].append(title)
            failures[reason] += 1
            progress['extra_failures'] = dict(failures)
        if raw is not None:
            persist(path, raw, title=title, selected=selected)


def edition_key(row):
    return row['행정규칙ID'], row['행정규칙일련번호']


def title_search_editions(source, date, titles):
    """Recover title-only provenance from the same hashed selection evidence.

    A title search can also return a ministry that has an organization catalog.
    The ministry name alone cannot distinguish the two selection routes.
    """
    catalog_path = source / 'catalog.json'
    if not catalog_path.exists():
        return set()
    checkpoint = strict_json(catalog_path.read_bytes())
    result = set()
    if checkpoint.get('date') != date or checkpoint.get('policy') != POLICY:
        return result
    for receipt in checkpoint['pages']:
        title = receipt.get('title')
        if title not in titles or receipt.get('selected') is not True:
            continue
        path = extra_path(title)
        raw = read_catalog_page(source, path, receipt) if receipt.get('path') == path else None
        if raw is None:
            raise ValueError(EXTRA_ROW_INVALID)
        result.update(edition_key(row) for row in parse_extra_page(safe_raw(raw), title, date))
    return result


def catalog(client, out, date, kind_counts=None, *, extra_titles=None, progress=None, extra_editions=None):
    """Replay sanitized selection pages; only detail bytes are law originals."""
    checkpoint = out / 'catalog.json'
    cached = strict_json(checkpoint.read_bytes()) if checkpoint.exists() else {}
    cached = ({r['path']: r for r in cached['pages']}
              if cached.get('date') == date and cached.get('policy') == POLICY else {})
    receipts, rows = [], []
    extra_titles = load_extra_titles(required=True) if extra_titles is None else extra_titles
    if progress is None:
        progress = {}
    progress.update(extra_titles=len(extra_titles), extra_found=0, extra_already_in_scope=0, extra_not_found=[],
                    extra_ambiguous=[], extra_row_invalid=[], extra_kinds=defaultdict(Counter), extra_failures={})
    if extra_editions is None:
        extra_editions = set()

    def persist(path, raw, **selection):
        target = out / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        receipts.append({'path': path, 'sha256': hashlib.sha256(raw).hexdigest(),
                         'role': 'sanitized_selection_evidence', **selection})
        # Persist each page before any subsequent request can hit the budget.
        save(checkpoint, {'date': date, 'policy': POLICY, 'pages': receipts})

    for org, code in ORG.items():
        total, received = None, 0
        for page in range(1, 102):
            path = f'catalog/{code}/{page}.json'
            raw = read_catalog_page(out, path, cached.get(path, {}))
            if raw is None:
                doc, _ = client.get('lawSearch.do', {'target': 'admrul', 'nw': '1', 'org': code,
                    'search': 1, 'display': 100, 'page': page, 'sort': 'lasc'})
                clean, _ = sanitized(doc, getattr(client, 'credential', ''))
                raw = encode(clean)  # selection evidence; never claimed as an original
            doc = safe_raw(raw, getattr(client, 'credential', ''))
            batch, count = parse_page(doc, org, page, date, kind_counts, extra_titles)
            # Apply to fresh and cached pages before accepting either ministry.
            # A retired/wrong code must not publish the other ministry alone.
            if count < 10:
                raise ValueError('ADMRUL_ORG_CATALOG_TOO_SMALL')
            if total is not None and count != total:
                raise ValueError('ADMRUL_CATALOG_CHANGED')
            total = count
            persist(path, raw)
            rows.extend(batch)
            received += len(batch)
            if received == total:
                break
            if received > total or len(batch) != 100:
                raise ValueError('ADMRUL_CATALOG_INCOMPLETE')
        else:
            raise ValueError('ADMRUL_CATALOG_PAGE_LIMIT')
    # Duplicates are judged once both ministries are fully read, so an accepted
    # pair may sit on different pages; every other repeat still fails the list.
    check_duplicates(rows, extra_titles)
    collect_extra_catalog(client, out, date, cached, persist, rows, extra_titles, progress, extra_editions)
    return rows


class BodyHTML(HTMLParser):
    """Extract text, replacing images and discarding active/embedded subtrees.

    Attributes are never copied except a plain image alt label. Counts describe
    parsed img/script start tags (including those inside discarded subtrees);
    script/style raw text is not reparsed as markup.
    """
    DROP = {'script', 'style', 'iframe', 'object'}
    # Keep subtree handling identical across Python parser releases/backports.
    CDATA_CONTENT_ELEMENTS = ('script', 'style')

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.suppressed = []
        self.has_text = False
        self.images_removed = 0
        self.scripts_removed = 0

    def handle_starttag(self, tag, attrs):
        if tag == 'img':
            self.images_removed += 1
        if tag == 'script':
            self.scripts_removed += 1
        if tag in self.DROP:
            if not self.suppressed:
                self.parts.append(' ')
            self.suppressed.append(tag)
            return
        if self.suppressed:
            return
        if tag == 'img':
            alt = dict(attrs).get('alt') or ''
            # Alt is plain text, never retained HTML or executable URL content.
            alt = re.sub(r'<[^>]*>', '', alt)
            alt = re.sub(r'javascript:[^\s]*', '', alt, flags=re.I)
            alt = ' '.join(alt.split())
            self.parts.append(f'[이미지: {alt}]' if alt else '[이미지]')
        elif tag in {'p', 'div', 'br', 'tr', 'li', 'td', 'th'}:
            self.parts.append('\n')

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)
        # HTMLParser otherwise stays in raw-text mode after <script/>/<style/>.
        if tag in {'script', 'style'}:
            self.clear_cdata_mode()

    def handle_endtag(self, tag):
        if self.suppressed:
            if tag == self.suppressed[-1]:
                self.suppressed.pop()
                if not self.suppressed:
                    self.parts.append(' ')
            return
        if tag in {'p', 'div', 'tr', 'li'}:
            self.parts.append('\n')

    def handle_data(self, value):
        if not self.suppressed:
            self.parts.append(value)
            self.has_text = self.has_text or bool(value.strip())


def body_text(value, removals=None):
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        value = '\n'.join(value)
    if not isinstance(value, str):
        raise ValueError('ADMRUL_BODY_SHAPE')
    if re.search(r'</?[A-Za-z][^>]*>', value):
        parser = BodyHTML()
        parser.feed(value)
        parser.close()
        if removals is not None:
            for key in ('images_removed', 'scripts_removed'):
                removals[key] = removals.get(key, 0) + getattr(parser, key)
        value = ''.join(parser.parts) if parser.has_text else ''
    # Keep the existing non-whitespace threshold; image labels alone are not body text.
    if not value.strip():
        raise ValueError('ADMRUL_BODY_MISSING')
    return value.strip()


# A whole line that is only a part/chapter/section heading (제9장 보칙). Splitting at 제N조
# leaves such a line at the end of the preceding article's piece.
HEADING_LINE = re.compile(r'제\d+(?:의\d+)?[편장절관](?:\s+[^\n]{1,60})?')
# What may follow 제N조(제목) in a deleted article: <삭제>, 삭제, 삭제 <2010. 4. 30.>.
DELETED_REST = re.compile(r'<삭제>|삭제(?:\s*<\s*\d{4}\s*\.\s*\d{1,2}\s*\.\s*\d{1,2}\s*\.?\s*>)?')


def heading_lines(piece):
    return [line for line in piece.split('\n') if HEADING_LINE.fullmatch(line.strip())]


def without_headings(piece):
    return '\n'.join(line for line in piece.split('\n')
                     if not HEADING_LINE.fullmatch(line.strip())).strip()


def deleted_only(match, piece):
    """True if the piece is 제N조(제목) followed by a deletion mark only (and heading lines)."""
    rest = without_headings(piece[len(match[0].strip()):])
    return bool(DELETED_REST.fullmatch(rest))


def merge_repeat(run):
    """One row for consecutive pieces with the same label, or None (left to fail).

    run: [(match, piece), ...]. Only two shapes are recovered; nothing is guessed.
    """
    pieces = [p for _, p in run]
    # (가) The same article printed twice: identical once heading lines are set aside.
    # The piece carrying a heading line is kept so no original text is dropped.
    if len({without_headings(p) for p in pieces}) == 1:
        headed = {p for p in pieces if heading_lines(p)}
        if len(headed) > 1:
            return None
        m, piece = next(((m, p) for m, p in run if p in headed), run[0])
        return [run[0][0][1], m[2] or '', piece]
    # (나) A deleted article and a live article sharing one number: every line is kept in
    # original order and the row takes the live article's title.
    live = [(m, p) for m, p in run if not deleted_only(m, p)]
    if len(live) == 1:
        return [run[0][0][1], live[0][0][2] or '', '\n'.join(pieces)]
    return None


def article_rows(value, removals=None):
    body = body_text(value, removals)
    matches = list(re.finditer(r'(?m)^\s*(제\d+조(?:의\d+)?)(?:\s*\(([^)\n]*)\))?', body))
    if not matches:
        return [[f'문단{i}', '', p.strip()] for i, p in enumerate(re.split(r'\n+', body), 1) if p.strip()]
    out = []
    if body[:matches[0].start()].strip():
        out.append(['전문', '', body[:matches[0].start()].strip()])
    runs = []
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
        piece = body[m.start():end].strip()
        if runs and runs[-1][0][0][1] == m[1]:
            runs[-1].append((m, piece))
        else:
            runs.append([(m, piece)])
    merged = 0
    for run in runs:
        if len(run) == 1:
            m, piece = run[0]
            out.append([m[1], m[2] or '', piece])
            continue
        row = merge_repeat(run)
        if row is None:
            raise ValueError('ADMRUL_DUPLICATE_ARTICLE')
        out.append(row)
        merged += len(run) - 1
    # A label repeated at separate places is never joined (that would reorder the text).
    if len({a[0] for a in out}) != len(out):
        raise ValueError('ADMRUL_DUPLICATE_ARTICLE')
    if removals is not None:
        removals['articles_merged'] = removals.get('articles_merged', 0) + merged
    return out


ATTACHMENT_ONLY_NOTICE = ('이 행정규칙의 본문은 법제처 국가법령정보센터에 글자로 게시되어 있지 않고 '
                          '이미지 또는 첨부파일로만 제공됩니다. 아래 첨부파일 또는 공식 링크에서 원문을 확인해야 합니다.')
ATTACHMENT_ONLY_STATUS = '본문 미게시(이미지·첨부파일로만 제공) · 공식 링크에서 원문 확인'
ATTACHMENT_LINK = re.compile(r'http://law\.go\.kr/flDownload\.do\?flSeq=[0-9]{1,20}')


def attachment_values(value):
    if value is None or value == '':
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return value
    raise ValueError('ADMRUL_ATTACHMENT_SHAPE')


def attachment_row(value):
    """The 안내 row for a rule whose body is posted only as images/attachments.

    Raises ADMRUL_BODY_MISSING when there is no attachment link (nothing to point to).
    Names and links are copied unchanged; the files are never fetched or read.
    """
    if not value:
        raise ValueError('ADMRUL_BODY_MISSING')
    if not isinstance(value, dict) or set(value) - {'첨부파일링크', '첨부파일명'}:
        raise ValueError('ADMRUL_ATTACHMENT_SHAPE')
    links = attachment_values(value.get('첨부파일링크'))
    names = attachment_values(value.get('첨부파일명'))
    if not links:
        raise ValueError('ADMRUL_BODY_MISSING')
    if len(names) != len(links) or any(not ATTACHMENT_LINK.fullmatch(link) for link in links):
        raise ValueError('ADMRUL_ATTACHMENT_SHAPE')
    for name in names:
        if not name.strip() or any(unicodedata.category(c)[0] == 'C' or unicodedata.category(c) in {'Zl', 'Zp'}
                                   for c in name):
            raise ValueError('ADMRUL_ATTACHMENT_SHAPE')
    lines = [f'첨부: {name} {link}' for name, link in zip(names, links)]
    return ['안내', '', '\n'.join([ATTACHMENT_ONLY_NOTICE, *lines])]


def validate_raw(raw, row, date, credential='', removals=None, *, extra_titles=(),
                 title_search=False, observed_codes=None):
    doc = safe_raw(raw, credential)
    service = doc.get('AdmRulService') if isinstance(doc, dict) else None
    if not isinstance(service, dict):
        raise ValueError('ADMRUL_DETAIL_SHAPE')
    basic = service.get('행정규칙기본정보')
    actual, expected = checked_row(basic, date, extra_titles), checked_row(row, date, extra_titles)
    if actual != expected or exclusion(actual, extra_titles):
        raise ValueError('ADMRUL_METADATA_MISMATCH')
    if text(basic, '현행여부') != 'Y':
        raise ValueError('ADMRUL_NOT_CURRENT')
    org_code = text(basic, '소관부처코드')
    if title_search:
        if not re.fullmatch(r'[0-9]+|[A-Z][0-9]{6}', org_code):
            raise ValueError('ADMRUL_EXTRA_ORG_CODE_INVALID')
        if observed_codes is not None:
            observed_codes.setdefault(org_label(actual['소관부처명']), org_code)
    else:
        requested = row.get('요청부처') or current_org(actual['소관부처명'])
        if org_code != ORG.get(requested):
            raise ValueError('ADMRUL_ORG_CODE_MISMATCH')
    # Guide declares 조문내용, not the normal law's 조문/조문단위 envelope.
    # No guessed dictionary flattening: a different JSON nesting must be reviewed.
    attachment_only = False
    try:
        articles = article_rows(service.get('조문내용'), removals)
    except ValueError as exc:
        # No body text at all (empty, image tags only): point to the posted attachments
        # instead of failing, but never invent body text. No attachment link still fails.
        if str(exc) != 'ADMRUL_BODY_MISSING':
            raise
        articles = [attachment_row(service.get('첨부파일'))]
        attachment_only = True
    if service.get('부칙'):
        value = service['부칙']
        if isinstance(value, dict):
            value = value.get('부칙내용')
        articles.append(['부칙', '', body_text(value, removals)])
    if removals is not None:
        removals['attachment_only'] = attachment_only
    return actual, articles


def code(exc, fallback):
    value = str(exc)
    return value if value in BUDGET_REASONS or re.fullmatch(r'(?:ADMRUL|CREDENTIAL|COLLECTION)_[A-Z_]+', value) else fallback


def _site(frame):
    """'file.py:function:line' from one traceback frame, or None if any part looks unusual."""
    name, func = Path(frame.filename).name, frame.name
    if (re.fullmatch(r'[A-Za-z0-9_]{1,64}\.py', name) and re.fullmatch(r'<?[A-Za-z_][A-Za-z0-9_]{0,63}>?', func)
            and isinstance(frame.lineno, int)):
        return f'{name}:{func}:{frame.lineno}'
    return None


def failure_site(exc):
    """Exception class and raise location only, for unexpected errors.

    Never the message, arguments, response body, URL or credential: a message may
    echo request parameters. 'where' is the innermost frame; 'admrul_where' is the
    deepest frame in this module (e.g. which checked_row field reached check_date).
    """
    cls = type(exc).__name__
    frames = traceback.extract_tb(exc.__traceback__)
    own = [f for f in frames if Path(f.filename).name == Path(__file__).name]
    return {'exception': cls if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,63}', cls) else 'UNKNOWN',
            'where': _site(frames[-1]) if frames else None,
            'admrul_where': _site(own[-1]) if own else None}


EXTRA_FAILURES = ('extra_not_found', 'extra_ambiguous', 'extra_row_invalid')


def last_complete_count(out):
    path = out / LAST_COMPLETE_COUNT
    if path.exists():
        baseline = strict_json(path.read_bytes())
        if not isinstance(baseline, dict) or baseline.get('scope') != SCOPE:
            return None
        count = baseline.get('count')
        if type(count) is int and count > 0:
            return count
    return None


def restore_count(out, manifest):
    if manifest['status'] == 'COMPLETE' and manifest.get('scope') == SCOPE:
        save(out / LAST_COMPLETE_COUNT, {'scope': SCOPE, 'count': len(manifest['documents'])})


def scope_failure(count, previous_count):
    if count == 0:
        return 'ADMRUL_SCOPE_EMPTY'
    if previous_count is not None and 2 * count < previous_count:
        return 'ADMRUL_SCOPE_SHRANK'
    return None


def populated(value):
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return any(populated(item) for item in value)
    raise ValueError('ADMRUL_BODY_LOSS')


def check_sections(old, new):
    previous = old.get('AdmRulService') if isinstance(old, dict) else None
    current = new.get('AdmRulService') if isinstance(new, dict) else None
    if not isinstance(previous, dict) or not isinstance(current, dict):
        return  # A malformed incoming envelope is rejected by validate_raw.
    for key in ('조문내용', '부칙', '별표', '첨부파일'):
        before, after = previous.get(key, ''), current.get(key, '')
        if not isinstance(before, (str, dict, list)) or not isinstance(after, (str, dict, list)):
            raise ValueError('ADMRUL_BODY_LOSS')
        if key == '부칙':
            if isinstance(before, dict):
                before = before.get('부칙내용', before)
            if isinstance(after, dict):
                after = after.get('부칙내용', '')
        if populated(before) and not populated(after):
            raise ValueError('ADMRUL_BODY_LOSS')
    try:
        body_text(previous.get('조문내용'))
    except ValueError:
        return
    try:
        body_text(current.get('조문내용'))
    except ValueError:
        raise ValueError('ADMRUL_BODY_LOSS') from None


def review_received(client, out, manifest, extra_titles, extra_editions):
    day = datetime.fromisoformat(manifest['date']).date()
    state = manifest['review']
    due = []
    for entry in manifest['documents']:
        if not entry.get('reused'):
            continue
        when = datetime.fromisoformat(entry.get('checked_on') or entry.get('collected_at') or '0001-01-01').date()
        if day - when > REUSE_WINDOW:
            due.append((when, entry))
    remaining = len(due)
    for _, entry in sorted(due, key=lambda item: item[0]):
        if max(client.calls, state['calls']) >= ADMRUL_DAILY_LIMIT or state['streak'] >= 10:
            break
        target = out / entry['path']
        reason = None
        try:
            params = {'target': 'admrul', 'ID': entry['mst']}
            if isinstance(client, Client):
                _, raw = client.get('lawService.do', params, original=True, attempts=1)
            else:
                _, raw = client.get('lawService.do', params, original=True)
            old, new = strict_json(target.read_bytes()), strict_json(raw)
            check_sections(old, new)
            marks = dict(images_removed=0, scripts_removed=0, articles_merged=0)
            _, arts = validate_raw(raw, entry['row'], manifest['date'], getattr(client, 'credential', ''), marks,
                                   extra_titles=extra_titles, title_search=edition_key(entry['row']) in extra_editions)
            if old != new:
                write_raw(target, raw)
                entry.update(sha256=hashlib.sha256(raw).hexdigest(), reused=False, collected_at=stamp())
                state['changed'] += 1
            entry.pop('reason', None)
            entry.update(status='SUCCESS', articles=len(arts), **marks)
        except DailyLedgerError:
            raise
        except Exception as exc:
            reason = code(exc, 'ADMRUL_DETAIL_FAILED')
            if reason in BUDGET_REASONS:
                break
        entry['checked_on'] = manifest['date']
        state['calls'] += 1
        state['streak'] = state['streak'] + 1 if reason else 0
        if reason:
            failures = state['failures']
            failures[reason] = failures.get(reason, 0) + 1
        remaining -= 1
        save(out / 'manifest.json', manifest)
    if dest := os.getenv('GITHUB_STEP_SUMMARY'):
        with open(dest, 'a') as stream:
            print('admrul review', state['calls'], 'changed', state['changed'],
                  'failures', state['failures'], 'remaining', remaining, file=stream)
            if state['calls'] >= 50 and state['changed'] * 5 > state['calls']:
                print('admrul REVIEW_HIGH_CHANGE', file=stream)


def collect(client, out, date, kind_counts=None):
    out = Path(out)
    check_date(date, 'collection date')
    path = out / 'manifest.json'
    # A restored checkpoint may hold an earlier run's failure; it must not be
    # reported (or released) as this run's outcome.
    (out / 'attempt.json').unlink(missing_ok=True)
    previous = strict_json(path.read_bytes()) if path.exists() else {}
    old = {e['id']: e for e in previous.get('documents', [])}
    old_pending = {e['id']: e for e in previous.get('excluded', [])
                   if e.get('reason') == NOT_YET_EFFECTIVE and e.get('previous_edition_dropped')}
    manifest = {'schema': 2, 'policy': POLICY, 'scope': SCOPE, 'date': date, 'status': 'INCOMPLETE',
                'started_at': stamp(), 'documents': [], 'excluded': [], 'api_calls': 0}
    manifest['review'] = previous.get('review', {})
    if manifest['review'].get('day') != date:
        manifest['review'] = dict(day=date, calls=0, changed=0, failures={}, streak=0)
    previous_titles = ([e['title'] for e in old.values() if 'title' in e]
                       if previous.get('status') == 'COMPLETE' else previous.get('last_complete_titles', []))
    progress, extra_editions, observed_codes = {}, set(), {}
    manifest['last_complete_titles'] = previous_titles
    try:
        extra_titles = load_extra_titles(required=True)
        manifest['last_complete_titles'] = sorted(set(previous_titles).intersection(extra_titles))
        rows = catalog(client, out, date, kind_counts, extra_titles=extra_titles,
                       progress=progress, extra_editions=extra_editions)
    except DailyLedgerError:
        raise
    except Exception as exc:
        reason = code(exc, 'ADMRUL_CATALOG_FAILED')
        attempt = {'status': 'INCOMPLETE' if reason in BUDGET_REASONS else 'FAILED',
                   'reason': reason, 'api_calls': client.calls}
        if reason == 'ADMRUL_CATALOG_FAILED':
            attempt.update(failure_site(exc))
        if isinstance(exc, CatalogDuplicate):
            attempt.update(exc.details)
        save(out / 'attempt.json', attempt)
        # Never let a previous complete checkpoint publish after a list failure.
        manifest.update({k: progress.get(k, []) for k in EXTRA_FAILURES})
        manifest['catalog_failure'] = reason
        if reason == DAILY_CALL_CAP:
            manifest['stop_reason'] = reason
        manifest['documents'] = previous.get('documents', [])
        # Carried like documents, so a not-yet-effective mark survives a failed run.
        manifest['excluded'] = previous.get('excluded', [])
        save(path, manifest)
        return False
    finally:
        if progress and (summary := os.environ.get('GITHUB_STEP_SUMMARY')):
            line = ' '.join(f'{key}={json.dumps(value, ensure_ascii=False, sort_keys=True)}'
                            for key, value in progress.items())
            with open(summary, 'a', encoding='utf-8') as stream:
                stream.write(f'\n`{line}`\n')
    manifest.update({k: progress.get(k, []) for k in EXTRA_FAILURES})
    manifest['org_observed'] = public_names(r['소관부처명'] for r in rows)
    for row in rows:
        entry = {'id': row['행정규칙ID'], 'mst': row['행정규칙일련번호'],
                 'title': row['행정규칙명'], 'row': row, 'status': 'PENDING',
                 'images_removed': 0, 'scripts_removed': 0,
                 'articles_merged': 0, 'attachment_only': False,
                 'path': f"raw/{row['행정규칙ID']}/{row['행정규칙일련번호']}.json"}
        # Scope exclusions first, so the not-yet-effective list holds only rules
        # this collection would otherwise publish.
        reason = exclusion(row, extra_titles) or (NOT_YET_EFFECTIVE if row.get(NOT_YET_EFFECTIVE) else None)
        if reason == NOT_YET_EFFECTIVE:
            entry.update(effective=row['시행일자'], history_class=row['현행연혁구분'])
            # The edition in force is not kept: replaying an un-refetched old
            # original as today's 현행 could publish a wrong edition. The mark stays
            # on later runs until the new edition takes effect.
            # A listed in-force edition is a pair, not a dropped edition.
            dropped = None if row.get(CURRENT_EDITION) else old.get(entry['id']) or old_pending.get(entry['id'])
            if dropped:
                entry.update(previous_edition_dropped=True,
                             previous_mst=dropped.get('previous_mst', dropped.get('mst')))
        if reason:
            manifest['excluded'].append({**entry, 'reason': reason})
        else:
            cached = old.get(entry['id'], {})
            if cached.get('row') == row:
                # Preserve receipts for entries not reached before this run's budget.
                entry.update({k:cached[k] for k in ('sha256','collected_at','checked_on') if k in cached})
            manifest['documents'].append(entry)
    # Pair info lives on the not-yet-effective entry only, and only when the
    # in-force edition really went to documents (not excluded as out of scope).
    listed = {(e['id'], e['mst']) for e in manifest['documents']}
    for entry in manifest['excluded']:
        current = entry['row'].get(CURRENT_EDITION)
        if entry['reason'] == NOT_YET_EFFECTIVE and (entry['id'], current) in listed:
            entry.update(current_edition_listed=True, current_edition_mst=current)
    documents = manifest['documents']
    missing = set(manifest['last_complete_titles']) - {entry['title'] for entry in documents}
    for title in sorted(missing):
        print(f'::warning::ADMRUL_EXTRA_MISSING {title}')
    scope_error = scope_failure(len(documents), last_complete_count(out))
    budget = False
    for entry in documents:
        if budget or scope_error:
            break
        target = out / entry['path']
        cached = old.get(entry['id'], {})
        try:
            raw = target.read_bytes() if target.exists() else b''
            reuse = (cached.get('row') == entry['row'] and cached.get('sha256') == hashlib.sha256(raw).hexdigest())
            if not reuse:
                entry.pop('checked_on', None)
                _, raw = client.get('lawService.do', {'target': 'admrul', 'ID': entry['mst']}, original=True)
            safe_raw(raw, getattr(client, 'credential', ''))
            target.parent.mkdir(parents=True, exist_ok=True)
            if not reuse:
                target.write_bytes(raw)
                entry['checked_on'] = date
            entry.update(sha256=hashlib.sha256(raw).hexdigest(), reused=reuse,
                         collected_at=cached.get('collected_at', stamp()) if reuse else stamp())
            _, arts = validate_raw(raw, entry['row'], date, getattr(client, 'credential', ''), entry,
                                   extra_titles=extra_titles, title_search=edition_key(entry['row']) in extra_editions,
                                   observed_codes=observed_codes)
            entry.update(status='SUCCESS', articles=len(arts))
        except DailyLedgerError:
            raise
        except Exception as exc:
            reason = code(exc, 'ADMRUL_DETAIL_FAILED')
            entry.update(status='PENDING' if reason == DAILY_CALL_CAP else 'FAILED', reason=reason)
            if reason == DAILY_CALL_CAP:
                manifest['stop_reason'] = reason
            budget = reason in BUDGET_REASONS
        manifest['api_calls'] = client.calls
        save(path, manifest)
    if not budget and not scope_error and all(e.get('reused') or e['status'] == 'SUCCESS' for e in documents):
        review_received(client, out, manifest, extra_titles, extra_editions)
    if summary := os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(summary, 'a', encoding='utf-8') as stream:
            stream.write('\n`extra_org_codes=' + json.dumps(observed_codes, ensure_ascii=False, sort_keys=True) + '`\n')
    complete = not scope_error and collection_complete(documents)
    manifest['status'] = 'COMPLETE' if complete else 'INCOMPLETE'
    manifest['api_calls'] = client.calls
    manifest['finished_at'] = stamp()
    save(path, manifest)
    if scope_error:
        # Keep the failed list's diagnostics in the manifest, but refetch the list next run.
        (out / 'catalog.json').unlink(missing_ok=True)
        shutil.rmtree(out / 'catalog')
    save(out / 'collection-failures.json', [
        {k: e[k] for k in ('id', 'mst', 'title', 'status', 'reason') if k in e}
        for e in documents if e['status'] != 'SUCCESS'])
    if complete:
        save(out / LAST_COMPLETE_COUNT, {'scope': SCOPE, 'count': len(documents)})
    return complete


def only_budget(out):
    manifest = strict_json((out / 'manifest.json').read_bytes())
    budget_only, _, _ = collection_outcome(manifest, last_complete_count(out))
    return budget_only


def collection_outcome(manifest, previous_count=None):
    if manifest.get('catalog_failure'):
        reason = manifest['catalog_failure']
        if reason in BUDGET_REASONS:
            return True, 'PARTIAL_BUDGET', None
        return False, f'CATALOG_FAILED {safe_reason(reason)}', None
    reason, counts = partial_collection_outcome(manifest['documents'], ADMRUL_DOCUMENT_FAILURES)
    if scope_error := scope_failure(len(manifest['documents']), previous_count):
        return False, f'RUN_FAILURE {scope_error}', counts
    return reason == 'PARTIAL_BUDGET', 'COMPLETE' if manifest.get('status') == 'COMPLETE' else reason, counts


def build(source, dest):
    source, dest = Path(source), Path(dest)
    manifest = strict_json((source / 'manifest.json').read_bytes())
    if manifest.get('status') != 'COMPLETE' or not collection_complete(manifest['documents']):
        raise ValueError('ADMRUL_INCOMPLETE_COLLECTION')
    check_date(manifest['date'], 'admrul collection date')
    extra_titles = load_extra_titles()
    extra_editions = title_search_editions(source, manifest['date'], extra_titles)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
        stage = Path(temp)
        (stage / 'admrul/docs').mkdir(parents=True)
        entries, seen = {}, set()
        for e in manifest['documents']:
            row = checked_row(e['row'], manifest['date'], extra_titles)
            if (e['id'], e['mst'], e['title'], e['path']) != (
                    row['행정규칙ID'], row['행정규칙일련번호'], row['행정규칙명'],
                    f"raw/{e['id']}/{e['mst']}.json") or e['id'] in seen:
                raise ValueError('ADMRUL_MANIFEST_MISMATCH')
            seen.add(e['id'])
            if e['status'] != 'SUCCESS':
                continue
            raw = (source / e['path']).read_bytes()
            if hashlib.sha256(raw).hexdigest() != e['sha256']:
                raise ValueError('ADMRUL_RAW_HASH_MISMATCH')
            marks = {}
            _, arts = validate_raw(raw, e['row'], manifest['date'], removals=marks,
                                   extra_titles=extra_titles, title_search=edition_key(row) in extra_editions)
            if len(arts) != e['articles']:
                raise ValueError('ADMRUL_ARTICLE_COUNT_MISMATCH')
            # Recalculated from the exact original; a manifest without these keys predates them.
            if (marks['attachment_only'], marks.get('articles_merged', 0)) != (
                    e.get('attachment_only', False), e.get('articles_merged', 0)):
                raise ValueError('ADMRUL_MANIFEST_MISMATCH')
            doc = {'id': e['id'], 'mst': e['mst'], 'k': '행정규칙', 'kc': row['행정규칙종류'],
                   'org': row['소관부처명'], 't': e['title'], 'eff': iso(row['시행일자']),
                   'pub': iso(row['발령일자']), 'collected': iso(manifest['date']),
                   'st': ATTACHMENT_ONLY_STATUS if marks['attachment_only'] else
                         '현행(수집 기준) · 별표·첨부파일은 공식 링크에서 별도 확인',
                   'url': f"https://www.law.go.kr/LSW/admRulLsInfoP.do?admRulSeq={e['mst']}", 'a': arts}
            data = encode([doc])
            if len(data) > FILE_LIMIT:
                raise ValueError('ADMRUL_FILE_TOO_LARGE')
            (stage / f"admrul/docs/{e['mst']}.json").write_bytes(data)
            group = f"{e['title']} ({row['소관부처명']} {row['행정규칙종류']} {e['id']})"
            entries[group] = {k: doc[k] for k in ('id', 'mst', 't', 'kc', 'org', 'eff', 'pub', 'collected')}
            entries[group].update(bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
        if not entries:
            raise ValueError('ADMRUL_NO_SUCCESSFUL_DOCUMENTS')
        failures = [{k: e[k] for k in ('id', 'mst', 'title', 'reason') if k in e}
                    for e in manifest['documents'] if e['status'] == 'FAILED']
        save(stage / 'admrul/index.json', {'schema': 1, 'policy': POLICY, 'scope': SCOPE,
            'date': iso(manifest['date']), 'documents': entries, 'failures': failures,
            'excluded': [{k: e[k] for k in ('id', 'title', 'reason')} for e in manifest['excluded']]})
        result = verify(stage)
        dest.mkdir(parents=True, exist_ok=True)
        if (dest / 'admrul').exists():
            shutil.rmtree(dest / 'admrul')
        shutil.move(str(stage / 'admrul'), dest / 'admrul')
    return result


def verify(root, merge_meta=False):
    root = Path(root)
    index_path = root / 'admrul/index.json'
    if index_path.is_symlink() or index_path.stat().st_size > FILE_LIMIT:
        raise ValueError('ADMRUL_INDEX_INVALID')
    index = safe_raw(index_path.read_bytes())
    if index.get('schema') != 1 or index.get('policy') != POLICY or not index.get('documents'):
        raise ValueError('ADMRUL_INDEX_INVALID')
    check_date(index['date'].replace('-', ''), 'admrul asset date')
    extra_titles = load_extra_titles()
    expected, ids, msts, sizes = {index_path}, set(), set(), []
    for group, e in index['documents'].items():
        row = checked_row(dict(zip(('행정규칙ID','행정규칙일련번호','행정규칙명','행정규칙종류','소관부처명','발령일자','시행일자'),
            (e['id'],e['mst'],e['t'],e['kc'],e['org'],e['pub'].replace('-',''),e['eff'].replace('-','')))),
            index['date'].replace('-',''), extra_titles)
        if (e['kc'] not in (EXTRA_KINDS if e['t'] in extra_titles else KINDS) or row['행정규칙종류'] != e['kc']
                or exclusion(row, extra_titles)
                or e['id'] in ids or e['mst'] in msts or e['collected'] != index['date']):
            raise ValueError('ADMRUL_ASSET_METADATA')
        if group != f"{e['t']} ({e['org']} {e['kc']} {e['id']})":
            raise ValueError('ADMRUL_GROUP_INVALID')
        path = root / f"admrul/docs/{e['mst']}.json"
        if any(p.is_symlink() for p in (root/'admrul',path.parent,path)):
            raise ValueError('ADMRUL_PATH_INVALID')
        raw = path.read_bytes()
        if not 0 < len(raw) <= FILE_LIMIT or len(raw) != e['bytes'] or hashlib.sha256(raw).hexdigest() != e['sha256']:
            raise ValueError('ADMRUL_BYTES_OR_HASH_MISMATCH')
        docs = safe_raw(raw)
        if not isinstance(docs, list) or len(docs) != 1:
            raise ValueError('ADMRUL_DOCUMENT_SHAPE')
        d = docs[0]
        if any(d[k] != e[k] for k in ('id','mst','t','kc','org','eff','pub','collected')) or d['k'] != '행정규칙':
            raise ValueError('ADMRUL_INDEX_FILE_MISMATCH')
        if d['url'] != f"https://www.law.go.kr/LSW/admRulLsInfoP.do?admRulSeq={e['mst']}" or not d.get('a'):
            raise ValueError('ADMRUL_URL_OR_BODY_INVALID')
        if any(not isinstance(a,list) or len(a)!=3 or not all(isinstance(s,str) for s in a)
               or not a[0] or not a[2].strip() for a in d['a']) or len({a[0] for a in d['a']}) != len(d['a']):
            raise ValueError('ADMRUL_ARTICLES_INVALID')
        ids.add(e['id']); msts.add(e['mst']); expected.add(path); sizes.append(len(raw))
    if expected != {p for p in (root/'admrul').rglob('*') if p.is_file()}:
        raise ValueError('ADMRUL_UNLISTED_OR_MISSING_FILE')
    if merge_meta:
        meta_path = root / 'meta.json'
        meta = deepcopy(strict_json(meta_path.read_bytes()))
        previous = set(meta.get('admrul', {}))
        for key in previous:
            meta['groups'].pop(key, None)
        meta['alias'] = {a:g for a,g in meta['alias'].items() if g not in previous}
        meta['admrul'] = {}
        for group, e in index['documents'].items():
            if group in meta['groups']:
                raise ValueError('ADMRUL_GROUP_COLLISION')
            meta['groups'][group] = [f"admrul/{e['mst']}", e['t'], e['eff'], 0]
            meta['admrul'][group] = {k:e[k] for k in ('kc','org','collected')}
            # Existing law/curated aliases always win; scoped names stay addressable.
            for alias in (group, e['t'], e['t'].replace(' ',''), f"{e['org']} {e['t']}"):
                meta['alias'].setdefault(alias, group)
        raw = encode(meta)
        if len(raw) > META_LIMIT:
            raise ValueError('ADMRUL_META_TOO_LARGE')
        tmp = meta_path.with_suffix('.tmp')
        tmp.write_bytes(raw); tmp.replace(meta_path)
    return {'documents':len(ids), 'failed':len(index['failures']), 'max_file_bytes':max(sizes),
            'bytes':sum(sizes), 'deterministic_status':'PASS', 'official_original_review':'REVIEW_REQUIRED'}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('command', choices=('collect','build','verify'))
    ap.add_argument('--out', type=Path, default=Path('auto/admrul'))
    ap.add_argument('--dest', type=Path, default=Path('admrul-assets'))
    ap.add_argument('--seconds', type=int, default=660)
    ap.add_argument('--partial-ok', action='store_true')
    ap.add_argument('--merge-meta', action='store_true')
    args = ap.parse_args()
    try:
        if args.command == 'collect':
            # 공개 저장소: Actions 분 제한이 없어 Client 상한(약 58분) 안에서 길게 돈다.
            if not 60 <= args.seconds <= 3400:
                raise ValueError('ADMRUL_BUDGET_INVALID')
            credential = os.environ.get('LAW_OC', '')
            if not credential:
                print('ADMRUL_COMMAND_FAILED')
                report_collection_exit('ADMRUL_EXIT', False, 'CREDENTIAL_MISSING')
                return 1
            daily = collector_daily_calls(args.out, 'admrul', admrul_daily_ceiling, 'ADMRUL_DAILY_CALLS')
            kind_counts = {'kinds_observed': defaultdict(Counter), 'kinds_mapped': Counter()}
            try:
                complete = collect(Client(credential, seconds=args.seconds, daily=daily), args.out, today(), kind_counts)
                finish_daily_calls(daily)
            finally:
                # Only sanitized labels and counts go to the progress step, even on failure.
                write_outputs(**{k: json.dumps(v, ensure_ascii=False, sort_keys=True) for k, v in kind_counts.items()})
            manifest = strict_json((args.out / 'manifest.json').read_bytes())
            budget_only, reason, counts = collection_outcome(manifest, last_complete_count(args.out))
            print('ADMRUL_COMPLETE' if complete else 'ADMRUL_INCOMPLETE')
            report_collection_exit('ADMRUL_EXIT', complete, reason, counts)
            return 0 if complete or (args.partial_ok and budget_only) else 1
        result = build(args.out, args.dest) if args.command == 'build' else verify(args.dest, args.merge_meta)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except DailyLedgerError as exc:
        print(safe_reason(str(exc)))
        if args.command == 'collect':
            report_collection_exit('ADMRUL_EXIT', False, 'LEDGER_FAILED')
        return 1
    except Exception:
        print('ADMRUL_COMMAND_FAILED')
        if args.command == 'collect':
            report_collection_exit('ADMRUL_EXIT', False, 'RUN_FAILURE ADMRUL_COMMAND_FAILED')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
