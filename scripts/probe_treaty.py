#!/usr/bin/env python3
"""Describe treaty list and detail response shapes in a Job Summary."""
from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import re
import sys
import time

from secret_scan import variants

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from bblove_committee_release import gate
from bblove_extra_collect import numeric_count, serial
from bblove_storage import strict_json
from bblove_tax_p2_collect import BoundedClient, PilotBlocked


MAX_REQUESTS = 20
# law-egress can make up to three anonymous DRF preflight attempts on the same run.
EGRESS_ATTEMPTS = 3
SERIAL_KEY = '조약일련번호'
LANGUAGE_KEY = re.compile(r'한글|영문|언어|외국어|chrClsCd|lang', re.I)
BODY_KEY = re.compile(r'내용|본문|첨부|파일|attachment|content|body', re.I)
DATE_NUMBER_KEY = re.compile(r'일자|날짜|번호|date|number', re.I)
SAFE_KEY = re.compile(r'[A-Za-z가-힣_][A-Za-z가-힣0-9_ -]{0,63}')
HTML = re.compile(r'<(?:!doctype\b|/?[a-z][a-z0-9-]*(?=[\s/>]))', re.I)
LINK = re.compile(r'(?:https?://|^/|\.(?:pdf|hwp|hwpx|docx?)\b)', re.I)


def key_name(key):
    return key if SAFE_KEY.fullmatch(key) and not gate({'key': key}) else '(키 생략)'


def body_format(value):
    if isinstance(value, dict):
        return '객체'
    if isinstance(value, list):
        return '목록'
    if not isinstance(value, str) or not value.strip():
        return '내용 없음'
    if HTML.search(value):
        return 'HTML + 첨부 링크 가능' if re.search(r'href|src', value, re.I) else 'HTML'
    return '첨부 링크 가능' if LINK.search(value.strip()) else '텍스트'


def describe(key, value):
    if isinstance(value, str):
        shape = f'문자열 {len(value)}자'
    elif isinstance(value, list):
        shape = f'목록 {len(value)}개'
    elif isinstance(value, dict):
        shape = f'객체 키 {len(value)}개'
    elif type(value) in (int, float):
        shape = '숫자'
    else:
        shape = 'null' if value is None else '참거짓'
    if DATE_NUMBER_KEY.search(key) and (isinstance(value, str) or type(value) in (int, float)):
        content = str(value).strip()
        if content and len(content) <= 40 and any(char.isdecimal() for char in content):
            mask = ''.join('9' if c.isdecimal() else c if c in ' .-/:~' else '?' for c in content)
            shape += f' · 꼴 `{mask}`'
    if BODY_KEY.search(key):
        shape += f' · 형식 {body_format(value)}'
    return shape


def paths(node, prefix='', depth=4):
    if depth <= 0:
        return
    if isinstance(node, dict):
        for key, value in node.items():
            path = f'{prefix}.{key_name(key)}' if prefix else key_name(key)
            yield path, key, value
            yield from paths(value, path, depth - 1)
    elif isinstance(node, list) and node:
        yield from paths(node[0], prefix + '[]', depth)


def listing(doc):
    # The guide specifies the row and ID field but does not show the JSON wrapper.
    roots = [('', doc)]
    roots.extend((key_name(key), value) for key, value in doc.items() if isinstance(value, dict))
    for prefix, root in roots:
        if 'totalCnt' not in root:
            continue
        try:
            total = numeric_count(root['totalCnt'])
        except ValueError:
            return None, None, []
        for key, value in root.items():
            rows = [value] if isinstance(value, dict) else value
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                continue
            if key.casefold() == 'trty' or any(SERIAL_KEY in row for row in rows):
                path = '.'.join(part for part in (prefix, key_name(key)) if part)
                return total, path, rows
        return total, None, []
    return None, None, []


class Probe:
    def __init__(self, credential, transport=None, sleep=time.sleep):
        self.client = BoundedClient(credential, transport, request_limit=MAX_REQUESTS - EGRESS_ATTEMPTS)
        self.sleep = sleep
        self.lines = ['# 조약 응답 형식 진단']

    def request(self, title, endpoint, **params):
        self.lines.extend(('', f'### {title}'))
        raw = None
        for _ in range(2):
            if len(self.client.receipts) >= self.client.request_limit:
                self.lines.append('- 요청 상한 도달')
                return {}
            if self.client.receipts:
                self.sleep(1)
            try:
                raw, receipt = self.client.get(endpoint, {'target': 'trty', 'type': 'JSON', **params},
                                               label='treaty-shape')
                break
            except PilotBlocked:
                receipt = self.client.receipts[-1]
                status = receipt.get('http_status')
                if status is not None and not (status == 429 or 500 <= status < 600):
                    break
        if raw is None:
            status = receipt.get('http_status')
            self.lines.append(f'- 요청 실패 · HTTP {status}' if type(status) is int else '- 요청 실패')
            return {}
        try:
            doc = strict_json(raw)
        except (ValueError, RecursionError):
            head = raw[:256].lstrip().lower()
            kind = '기타'
            if head.startswith(b'<?xml'):
                kind = 'XML'
            elif HTML.search(head.decode('ascii', 'ignore')):
                kind = 'HTML'
            self.lines.append(f'- HTTP 200 · {kind} · {len(raw)}바이트 · JSON 해석 실패')
            return {}
        self.lines.append(f'- HTTP 200 · JSON · {len(raw)}바이트')
        if not isinstance(doc, dict):
            self.lines.append('- JSON 최상위가 객체가 아님')
            return {}
        fields = list(paths(doc))
        for path, key, value in fields:
            self.lines.append(f'- `{path}` · {describe(key, value)}')
        language_keys = sorted({path for path, key, _ in fields if LANGUAGE_KEY.search(key)})
        self.lines.append('- 언어 구분 키 · ' + (', '.join(f'`{p}`' for p in language_keys) or '없음'))
        return doc

    def list_response(self, title, **params):
        doc = self.request(title, 'lawSearch.do', display=20, page=1, **params)
        total, path, rows = listing(doc)
        self.lines.append(f'- totalCnt · {total if total is not None else "확인 실패"}')
        if path:
            self.lines.append(f'- 목록 행 위치 · `{path}`')
        keys = sorted({key_name(key) for row in rows for key in row})
        self.lines.append('- 목록 행 키 · ' + (', '.join(f'`{key}`' for key in keys) or '없음'))
        return rows

    def run(self):
        rows = self.list_response('전체 조약 목록')
        # The guide offers a title query but no exact tax-treaty category filter.
        tax_rows = self.list_response('조세조약 제목 검색 (검색 결과 수)', search=1, query='이중과세')
        picked = []
        for row in tax_rows + rows:
            try:
                sid = serial(row.get(SERIAL_KEY))
            except ValueError:
                continue
            if sid not in picked:
                picked.append(sid)
            if len(picked) == 3:
                break
        if not picked:
            self.lines.append('- 상세 요청 대상의 일련번호를 확인하지 못함')
        for number, sid in enumerate(picked, 1):
            for lang, code in (('한글', '010202'), ('영문', '010203')):
                self.request(f'상세 {number} · {lang}', 'lawService.do', ID=sid, chrClsCd=code)
        self.lines.append(f'\n- 실제 진단 요청 {len(self.client.receipts)}회 · 사전 검사 최대 {EGRESS_ATTEMPTS}회 · 합산 상한 {MAX_REQUESTS}회 (재시도 포함)')
        return '\n'.join(self.lines) + '\n'


def main():
    credential = os.environ.get('LAW_OC', '')
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if len(credential) < 4 or not summary:
        print('TREATY_PROBE_SETUP_FAILED')
        return 1
    try:
        # BoundedClient emits safe receipts by default in Actions. Keep probe output in the summary.
        with redirect_stdout(io.StringIO()):
            report = Probe(credential).run()
        if any(token.lower() in report.encode().lower() for token in variants(credential)):
            raise ValueError('TREATY_PROBE_CREDENTIAL')
        with open(summary, 'a', encoding='utf-8') as stream:
            stream.write(report)
    except (ValueError, OSError, RuntimeError):
        print('TREATY_PROBE_FAILED')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
