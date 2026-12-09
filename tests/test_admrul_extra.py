"""Offline title selection, replay and asset contracts for other ministries."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_admrul import A, DATE, Fake, meta, row


TITLE = '한국표준산업분류'
CODE = '1240000'
ALREADY = ('기술혁신형 중소기업 인증에 관한 고시', '신용회복목적회사 지정에 관한 고시',
           '재정경제부 소관 법령에 따른 행정처분 및 과태료의 가중처분에 관한 세부지침',
           '부동산가격안정심의위원회 운영규정', '외국환거래규정')


def extra_row(i=71, title=TITLE, org='통계청', kind='통계청고시'):
    # Same keys as the published agency catalog response, including no ministry code.
    return {**row(i, org, title, kind), 'id': str(i), '발령번호': '1', '생성일자': '20250101',
            '제개정구분명': '제정', '제개정구분코드': '1',
            '행정규칙상세링크': '/fixture'}


def extra_detail(item, code):
    basic = {**item, '현행여부': 'Y', '소관부처코드': code}
    return {'AdmRulService': {'행정규칙기본정보': basic, '조문내용': '제1조(목적) 합성 분류 근거.'}}


class ExtraFake(Fake):
    def __init__(self, pages, rows=None, details=None):
        super().__init__(rows)
        self.pages = pages
        self.extra_details = details or {}
        self.titles = tuple(pages)

    def get(self, endpoint, params, original=False):
        if endpoint == 'lawSearch.do' and 'query' in params:
            response = self.pages[params['query']]
            if isinstance(response, list):
                response = {'AdmRulSearch': {'totalCnt': len(response), 'admrul': response}}
        elif endpoint == 'lawService.do' and params['ID'] in self.extra_details:
            response = self.extra_details[params['ID']]
        else:
            return super().get(endpoint, params, original)
        self.calls += 1
        self.requests.append((endpoint, params, original))
        return response, A.encode(response)


class ExtraRules(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.out = self.root / 'raw'
        self.dest = self.root / 'assets'

    def test_selection_matches_exact_title_before_row_validation_and_isolates_errors(self):
        item = extra_row()
        next_edition = {**item, '행정규칙일련번호': '3', '시행일자': '20271001', '현행연혁구분': '예정'}
        old = [row(i, '재정경제부', title, '고시') for i, title in enumerate(ALREADY, 1)]
        pages = {
            TITLE: [{'행정규칙명': TITLE + ' 일부개정', '시행일자': '잘못된 날짜'}, item, next_edition],
            '다른 제목': [{'행정규칙명': '다른 제목 일부'}],
            '같은 이름': [extra_row(72, '같은 이름'), extra_row(73, '같은 이름')],
            '날짜 오류': [{**extra_row(74, '날짜 오류'), '시행일자': '20250231'}],
            '검색 한도 초과': {'AdmRulSearch': {'totalCnt': '101'}},
            **{r['행정규칙명']: [r] for r in old},
        }
        client = ExtraFake(pages, old)
        progress, editions = {}, set()
        rows = A.catalog(client, self.out, DATE, extra_titles=client.titles, progress=progress, extra_editions=editions)
        searched = [params for _, params, _ in client.requests if 'query' in params]
        self.assertEqual(searched, [
            {'target': 'admrul', 'nw': '1', 'search': 1, 'query': title, 'display': 100, 'page': 1}
            for title in pages])
        self.assertEqual(progress['extra_found'], 6)
        self.assertEqual(progress['extra_already_in_scope'], 5)
        self.assertEqual(progress['extra_failures'],
                         {A.EXTRA_NOT_FOUND: 1, A.EXTRA_AMBIGUOUS: 1, A.EXTRA_ROW_INVALID: 2})
        self.assertEqual(progress['extra_not_found'], ['다른 제목'])
        self.assertEqual(progress['extra_ambiguous'], ['같은 이름'])
        self.assertEqual(progress['extra_row_invalid'], ['날짜 오류', '검색 한도 초과'])
        self.assertEqual(progress['extra_kinds']['통계청']['통계청고시'], 5)
        self.assertEqual([r['요청부처'] for r in rows if r['행정규칙명'] in ALREADY], ['재정경제부'] * 5)
        current, pending = (r for r in rows if r['행정규칙명'] == TITLE)
        self.assertEqual(current['요청부처'], '통계청')
        self.assertEqual(pending[A.CURRENT_EDITION], current['행정규칙일련번호'])
        self.assertTrue(pending[A.NOT_YET_EFFECTIVE])
        self.assertEqual(editions, {A.edition_key(r) for r in (current, pending)})

    def test_extra_kind_mapping_is_exact(self):
        for org, kind, expected in (
            ('통계청', '통계청고시', '고시'), ('통계청', '고시', '고시'),
            ('통계청', '관세청고시', '관세청고시'), ('통계청', '세칙', '세칙'),
            ('통계청', '통계청고시 ', '통계청고시 '),
            ('산업통상부', '산업통상자원부고시', '산업통상자원부고시'),
            ('산업통상부', '산업통상부고시,재정경제부고시', '산업통상부고시,재정경제부고시'),
            ('기획재정부', '기획재정부고시', '기획재정부고시'),
            ('기획재정부', '재정경제부고시', '고시'),
        ):
            with self.subTest(org=org, kind=kind):
                parsed = A.metadata(extra_row(org=org, kind=kind), (TITLE,))
                self.assertEqual(parsed['행정규칙종류'], expected)
                self.assertEqual(A.exclusion(parsed, (TITLE,)), None if expected in A.KINDS else 'OUTSIDE_KINDS')

    def test_collect_build_verify_title_search_without_catalog_ministry_code(self):
        item = extra_row()
        sid = item['행정규칙일련번호']
        summary = self.root / 'summary.md'
        with patch.object(A, 'load_extra_titles', return_value=(TITLE,)), \
             patch.dict(A.os.environ, {'GITHUB_STEP_SUMMARY': str(summary)}):
            client = ExtraFake({TITLE: [item]}, details={sid: extra_detail(item, CODE)})
            self.assertTrue(A.collect(client, self.out, DATE))
            entry = json.loads((self.out / 'manifest.json').read_bytes())['documents'][-1]
            self.assertEqual((entry['title'], entry['status']), (TITLE, 'SUCCESS'))
            self.assertNotIn('소관부처코드', entry['row'])
            self.assertIn('extra_org_codes={"통계청": "1240000"}', summary.read_text())
            A.build(self.out, self.dest)
            meta(self.dest)
            self.assertEqual(A.verify(self.dest, merge_meta=True)['documents'], 3)
            index = json.loads((self.dest / 'admrul/index.json').read_bytes())
            self.assertEqual(index['documents'][f"{TITLE} (통계청 고시 {entry['id']})"]['kc'], '고시')
            (self.out / A.extra_path(TITLE)).write_bytes(b'{}')
            with self.assertRaisesRegex(ValueError, A.EXTRA_ROW_INVALID):
                A.build(self.out, self.dest)
        with patch.object(A, 'load_extra_titles', return_value=ALREADY):
            with self.assertRaisesRegex(ValueError, 'ADMRUL_ASSET_METADATA'):
                A.verify(self.dest)
        with patch.object(A, 'EXTRA_LIST', self.root / 'missing.json'):
            with self.assertRaisesRegex(ValueError, 'ADMRUL_ASSET_METADATA'):
                A.verify(self.dest)
            regular = self.root / 'regular'
            with patch.object(A, 'load_extra_titles', return_value=()):
                self.assertTrue(A.collect(Fake(), regular, DATE))
            A.build(regular, self.dest)
            self.assertEqual(A.verify(self.dest)['documents'], 2)

    def test_title_search_rejects_wrong_ministry_and_invalid_detail_code(self):
        item = extra_row()
        sid = item['행정규칙일련번호']
        for i, (detail, reason) in enumerate((
            (extra_detail({**item, '소관부처명': '관세청', '행정규칙종류': '고시'}, CODE),
             'ADMRUL_METADATA_MISMATCH'),
            (extra_detail(item, ''), 'ADMRUL_EXTRA_ORG_CODE_INVALID'),
            (extra_detail(item, '코드'), 'ADMRUL_EXTRA_ORG_CODE_INVALID'),
        )):
            with self.subTest(reason=reason, case=i), patch.object(A, 'load_extra_titles', return_value=(TITLE,)):
                out = self.root / str(i)
                client = ExtraFake({TITLE: [item]}, details={sid: detail})
                self.assertTrue(A.collect(client, out, DATE))
                entry = json.loads((out / 'manifest.json').read_bytes())['documents'][-1]
                self.assertEqual((entry['status'], entry['reason']), ('FAILED', reason))

    def test_organization_catalog_selection_takes_precedence_for_allowlisted_ministry(self):
        agency = row(1, '재정경제부', ALREADY[0], '고시')
        title_only = extra_row(72, ALREADY[1], '재정경제부', '고시')
        details = {r['행정규칙일련번호']: extra_detail(r, '1234') for r in (agency, title_only)}
        client = ExtraFake({ALREADY[0]: [agency], ALREADY[1]: [title_only]}, rows=[agency], details=details)
        with patch.object(A, 'load_extra_titles', return_value=client.titles):
            self.assertTrue(A.collect(client, self.out, DATE))
            entries = {e['title']: e for e in json.loads((self.out / 'manifest.json').read_bytes())['documents']}
            self.assertEqual(entries[ALREADY[0]]['reason'], 'ADMRUL_ORG_CODE_MISMATCH')
            self.assertEqual(entries[ALREADY[1]]['status'], 'SUCCESS')
            self.assertEqual(A.build(self.out, self.dest)['documents'], 1)

    def test_title_named_checkpoint_survives_reordering_and_addition(self):
        first = ExtraFake({TITLE: []})
        A.catalog(first, self.out, DATE, extra_titles=first.titles)
        second_title = '새 가상 고시'
        second = ExtraFake({second_title: [], TITLE: []})
        A.catalog(second, self.out, DATE, extra_titles=second.titles)
        self.assertEqual([p['query'] for _, p, _ in second.requests], [second_title])
        receipt = json.loads((self.out / 'catalog.json').read_bytes())['pages'][-1]
        self.assertEqual(receipt['title'], TITLE)
        self.assertEqual(receipt['path'], f'catalog/extra/{hashlib.sha256(TITLE.encode()).hexdigest()[:16]}.json')
        self.assertEqual(receipt['role'], 'sanitized_selection_evidence')

    def test_repository_config_fails_collection_before_any_request(self):
        self.assertEqual(len(A.load_extra_titles(required=True)), 40)
        path = self.root / 'titles.json'
        entry = {'title': TITLE, 'linked': ['조세특례제한법'], 'why': '합성'}
        for raw in (None, b'{', A.encode({'source': '합성', 'items': [entry, entry]}),
                    A.encode({'source': '합성', 'items': [{**entry, 'title': ' '}]})):
            with self.subTest(raw=raw):
                if raw is not None:
                    path.write_bytes(raw)
                with patch.object(A, 'EXTRA_LIST', path):
                    client = Fake()
                    self.assertFalse(A.collect(client, self.out, DATE))
                    self.assertEqual(client.calls, 0)
                    attempt = json.loads((self.out / 'attempt.json').read_bytes())
                    self.assertEqual(attempt['reason'], A.EXTRA_LIST_INVALID)
