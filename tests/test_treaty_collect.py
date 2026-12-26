from datetime import datetime, timedelta
import json
import os
import unittest
from unittest.mock import patch
import zipfile

import test_extra_collect as extra
from test_extra_collect import CREDENTIAL, Transport, detail, listing, law, raw_bytes
from bblove_extra_collect import collect
from bblove_treaty_collect import (LANGUAGES, LEGACY_QUERIES, LENGTH_BINS, MAX_SHAPE_PATHS, MULTILATERAL_ROOT,
                                  QUERIES, ROOT, TreatyCheckpoint)
from collect_extra import main, next_work_day, package, report, summaries, verify
from extra_release_resume import DISCARD_FILE, latest_release, restore


SATURDAY = datetime(2026, 12, 5, 13, tzinfo=law.KST)
TAG = 'extra-20261205-r1-a1-partial'


def treaty_list(ids, changes=None, total=None):
    changes = changes or {}
    return {'TrtySearch': {'totalCnt': len(ids) if total is None else total,
                           'Trty': [{'조약일련번호': sid, '조약구분명': '양자',
                                     '발효일자': changes.get(sid, '20200101'),
                                     '관보게제일자': '20191231'} for sid in ids]}}


def query_responses(*groups):
    return [treaty_list(group) for group in (*groups, *([[]] * (len(QUERIES) - len(groups))))]


def treaty(sid, body, attachments=None, *, field=True, root=ROOT):
    doc = {'조약내용': {'조약내용': body},
           '조약기본정보': {'조약일련번호': sid, '조약번호': '가-42', '조약명_한글': '가상 조약',
                      '조약명_영문': 'Sample treaty', '조약구분코드': 1, '서명일자': '20191201'}}
    if field:
        doc['추가정보'] = {'체결대상국가한글': '가상국', '국가코드': 'XX',
                      '양자조약분야코드': 'TA', '양자조약분야명': '조세'}
    if attachments is not None:
        doc['첨부파일'] = attachments
    return {root: doc}


class TreatyTransport(Transport):
    def __init__(self, answers):
        super().__init__(answers)
        self.requests = []

    def __call__(self, request, timeout):
        from urllib.parse import parse_qs, urlsplit
        self.requests.append({key: values[0] for key, values in parse_qs(urlsplit(request.full_url).query).items()})
        return super().__call__(request, timeout)


class TreatyTests(unittest.TestCase):
    setUp = extra.Extra.setUp

    def run_collect(self, answers, limit=1500, current=SATURDAY, out=None):
        out = out or self.out
        transport = TreatyTransport(answers)
        daily = law.DailyCalls(out, limit, filename='daily-calls-extra.json', ceiling=lambda _: 1500)
        client = law.Client(CREDENTIAL, daily=daily, transport=transport)
        client.interval = 0
        with patch.object(law, 'now', return_value=current), patch('bblove_treaty_collect.now', return_value=current):
            with patch.object(extra.Checkpoint, 'refresh_catalog', lambda *_: None):
                reason = collect(client, out, current.date())
        return reason, transport.requests

    def test_title_union_language_pair_raw_shape_and_summary(self):
        korean = treaty('1', '', {'첨부파일명': '본문', '첨부파일링크': '/sample'})
        english = treaty('1', 'English', {'첨부파일명': ['Text', ''], '첨부파일링크': ['/english', '']})
        alternate = {'MultiTrtyService': {'value': 'should never appear in diagnostics'}}
        with patch('bblove_treaty_collect.PAGE_SIZE', 1):
            result, requests = self.run_collect([
                treaty_list(['1'], total=2), treaty_list(['2'], total=2),
                treaty_list(['2']), *query_responses()[2:],
                korean, english, treaty('2', '한글', field=False),
                alternate, listing('expc', []), listing('detc', [])
            ])
        self.assertEqual(result, 'DETAILS_ATTEMPTED')
        self.assertEqual([(r['query'], r['search'], r['page']) for r in requests[:7]],
                         [('이중과세', '1', '1'), ('이중과세', '1', '2'),
                          ('조세', '1', '1'), ('탈세', '1', '1'), ('세무', '1', '1'),
                          ('납세', '1', '1'), ('면세', '1', '1')])
        self.assertEqual([(r['ID'], r['chrClsCd']) for r in requests[7:11]],
                         [(sid, code) for sid in ('1', '2') for code in LANGUAGES.values()])
        self.assertEqual([r['target'] for r in requests[-2:]], ['expc', 'detc'])
        folder = self.root / 'release'
        row = package(self.out, folder, self.root / 'scan')['targets']['trty']
        self.assertEqual(row['search_totals'], dict(zip(QUERIES, (2, 1, 0, 0, 0, 0))))
        self.assertEqual((row['listed'], row['count'], row['english_missing'], row['korean_body_missing']),
                         (2, 2, 1, 1))
        self.assertEqual(row['unexpected_roots'], {'MultiTrtyService': 1})
        self.assertEqual(row['language_status']['en']['FAILED'], 1)
        self.assertFalse(row['complete'])
        self.assertEqual(row['fields'], [{'code': '', 'name': '', 'count': 1},
                                         {'code': 'TA', 'name': '조세', 'count': 1}])
        with zipfile.ZipFile(folder / 'trty.zip') as bundle:
            self.assertEqual(bundle.read('raw/1/ko.json'), raw_bytes(korean))
            self.assertEqual(bundle.read('raw/1/en.json'), raw_bytes(english))
            self.assertNotIn('raw/2/en.json', bundle.namelist())
            first, second = map(json.loads, bundle.read('records.jsonl').splitlines())
        self.assertEqual(first['attachments'], {'ko': {'names': ['본문'], 'links': ['/sample']},
                                               'en': {'names': ['Text'], 'links': ['/english']}})
        self.assertEqual(first['body_length'], {'ko': 0, 'en': 7})
        self.assertEqual((first['country_ko'], first['country_code'], first['gazette']), ('가상국', 'XX', '20191231'))
        self.assertIsNone(second['body']['en'])
        self.assertEqual(row['korean_body_lengths']['0'], {'count': 1, 'with_attachments': 1})
        path = self.root / 'summary'
        with patch.dict(os.environ, {'GITHUB_STEP_SUMMARY': str(path)}):
            report(self.out)
        text = path.read_text()
        for item in ('MultiTrtyService', '영문 없음 1', '한글 본문 없음 1', '이중과세 · totalCnt 2'):
            self.assertIn(item, text)
        self.assertNotIn('should never appear', text)

    def test_length_boundaries_and_total_failures(self):
        lengths = (0, 1, 999, 1000, 4999, 5000, 19999, 20000)
        ids = [str(i) for i in range(1, len(lengths) + 2)]
        details = [doc for sid, n in zip(ids, lengths)
                   for doc in (treaty(sid, '가' * n, {'첨부파일명': '본문'} if n == 5000 else None),
                               treaty(sid, 'Text'))]
        result, requests = self.run_collect([
            *query_responses(ids), *details, b'<html>Error</html>',
            {'BothTrtyService': {'조약내용': {}}}, listing('expc', []), listing('detc', [])
        ])
        self.assertEqual(result, 'DETAILS_ATTEMPTED')
        self.assertEqual(sum(r.get('ID') == ids[-1] for r in requests), 2)
        cp = TreatyCheckpoint(self.out)
        row = cp.counts()
        self.assertEqual([row['korean_body_lengths'][label]['count'] for label in LENGTH_BINS], [1, 2, 2, 2, 1])
        self.assertEqual(row['korean_body_lengths']['5000-19999']['with_attachments'], 1)
        self.assertEqual(row['failed'], 1)
        self.assertFalse(cp.raw_path(ids[-1], 'ko').exists())
        self.assertFalse(cp.raw_path(ids[-1], 'en').exists())

    def test_multilateral_detail_uses_same_fields_and_preserves_root(self):
        korean = treaty('1', '다자조약', field=False, root=MULTILATERAL_ROOT)
        english = treaty('1', 'Multilateral treaty', field=False, root=MULTILATERAL_ROOT)
        self.run_collect([*query_responses(['1']), korean, english, listing('expc', []), listing('detc', [])])
        dest = self.root / 'release'
        row = package(self.out, dest, self.root / 'scan')['targets']['trty']
        self.assertTrue(row['complete'])
        self.assertEqual(row['unexpected_shapes'], [])
        self.assertEqual(row['unexpected_roots'], {})
        with zipfile.ZipFile(dest / 'trty.zip') as bundle:
            record = json.loads(bundle.read('records.jsonl'))
            self.assertEqual(bundle.read('raw/1/ko.json'), raw_bytes(korean))
        self.assertEqual(record['root'], MULTILATERAL_ROOT)
        self.assertEqual(record['body'], {'ko': '다자조약', 'en': 'Multilateral treaty'})
        self.assertEqual([record[key] for key in ('field_code', 'field_name', 'country_ko', 'country_code')],
                         ['', '', '', ''])

    def test_wrong_multilateral_shape_reports_only_bounded_key_paths(self):
        wrong = {MULTILATERAL_ROOT: {
            '다른위치': [{'문서본문': 'private payload value', '세부': {'이름': 'private nested value'}}],
            **{f'키{i:02}': 'omitted value' for i in range(100)},
        }}
        missing_identity = treaty('1', 'unverified body', root=MULTILATERAL_ROOT)
        del missing_identity[MULTILATERAL_ROOT]['조약기본정보']['조약일련번호']
        self.run_collect([*query_responses(['1']), wrong, missing_identity,
                          listing('expc', []), listing('detc', [])])
        dest = self.root / 'release'
        row = package(self.out, dest, self.root / 'scan')['targets']['trty']
        cp = TreatyCheckpoint(self.out)
        self.assertEqual(cp.statuses('1'), {'ko': 'FAILED', 'en': 'FAILED'})
        self.assertFalse((cp.out / 'raw').exists())
        self.assertEqual(row['unexpected_roots'], {MULTILATERAL_ROOT: 2})
        self.assertEqual(len(row['unexpected_shapes']), MAX_SHAPE_PATHS)
        self.assertIn(f'{MULTILATERAL_ROOT}.다른위치.세부.이름', row['unexpected_shapes'])
        self.assertIn(f'{MULTILATERAL_ROOT}.조약내용.조약내용', row['unexpected_shapes'])
        for path in (dest / 'manifest.json', cp.errors_path):
            text = path.read_text()
            for value in ('private payload value', 'private nested value', 'omitted value', 'unverified body'):
                self.assertNotIn(value, text)
        after = SATURDAY + timedelta(days=1)
        _, requests = self.run_collect([wrong, missing_identity], current=after)
        self.assertEqual([request['chrClsCd'] for request in requests], list(LANGUAGES.values()))
        self.assertEqual(self.run_collect([], current=after), ('DETAILS_ATTEMPTED', []))

    def test_english_failures_are_daily_then_weekly_and_survive_release_restore(self):
        invalid_root = {'Unexpected': {'field': 'private response value'}}
        monday = SATURDAY + timedelta(days=2)
        self.run_collect([*query_responses(['1']), treaty('1', '한글'), invalid_root,
                          listing('expc', []), listing('detc', [])], current=monday)
        for offset in (0, 1, 2):
            day = monday + timedelta(days=offset)
            if offset:
                _, requests = self.run_collect([invalid_root], current=day)
                self.assertEqual([(r['ID'], r['chrClsCd']) for r in requests], [('1', LANGUAGES['en'])])
            self.assertEqual(self.run_collect([], current=day), ('DETAILS_ATTEMPTED', []))
        partial = self.root / 'weekly'
        manifest = package(self.out, partial, self.root / 'weekly-scan')
        row = manifest['targets']['trty']
        self.assertEqual(row['en_failures'], [{
            'id': '1', 'reason': 'TREATY_ROOT_INVALID', 'consecutive': 3,
            'last_attempt_kst': (monday + timedelta(days=2)).date().isoformat(),
        }])
        self.assertEqual(row['language_status']['en']['FAILED'], 1)
        self.assertFalse(manifest['complete'])
        self.assertFalse(row['complete'])
        self.assertEqual(row['english_missing'], 1)
        self.assertNotIn('private response value', (partial / 'manifest.json').read_text())
        self.assertEqual({path.name for path in partial.iterdir()}, {'manifest.json', 'resume.zip', 'trty.zip'})
        restored = self.root / 'restored-weekly'
        self.assertEqual(restore(restored, partial, TAG, verify, summaries)['trty'], f'Release {TAG}')
        before = monday + timedelta(days=8)
        self.assertEqual(self.run_collect([], current=before, out=restored), ('DETAILS_ATTEMPTED', []))
        changed = {ROOT: {'조약내용': {}}}
        _, requests = self.run_collect([changed], current=before + timedelta(days=1), out=restored)
        self.assertEqual(len(requests), 1)
        failure = TreatyCheckpoint(restored).outcomes('1')['en']
        self.assertEqual((failure['reason'], failure['consecutive']), ('TREATY_BODY_MISSING', 1))
        self.assertEqual(self.run_collect([], current=before + timedelta(days=2), out=restored),
                         ('DETAILS_ATTEMPTED', []))
        _, requests = self.run_collect([treaty('1', 'English')], current=before + timedelta(days=8), out=restored)
        self.assertEqual(len(requests), 1)
        row = summaries(restored)['trty']
        self.assertTrue(row['complete'])
        self.assertEqual(row['english_missing'], 0)
        self.assertEqual(row['en_failures'], [])

    def test_korean_transport_failure_retries_next_day_and_round_trips(self):
        sunday = SATURDAY + timedelta(days=1)
        self.run_collect([*query_responses(['1']), extra.HTML_ERRORS[0], treaty('1', 'English'),
                          listing('expc', []), listing('detc', [])])
        cp = TreatyCheckpoint(self.out)
        failure = {'status': 'FAILED', 'keys': [], 'reason': 'REQUEST_FAILED_AFTER_RETRIES',
                   'consecutive': 1, 'last_attempt_kst': SATURDAY.date().isoformat(), 'weekly': False}
        self.assertEqual(cp.outcomes('1')['ko'], failure)
        self.assertEqual(next_work_day(self.out, SATURDAY.date()), sunday.date())
        self.assertEqual(self.run_collect([]), ('DETAILS_ATTEMPTED', []))
        self.assertEqual(cp.counts().keys(), {
            'total', 'listed', 'received', 'failed', 'excluded', 'remaining', 'catalog_day',
            'search_totals', 'search_progress', 'treaty_query_filtered', 'language_status', 'english_missing',
            'korean_body_missing', 'unexpected_roots', 'unexpected_shapes', 'privacy_rules',
            'fields', 'korean_body_lengths', 'en_failures',
        })
        dest = self.root / 'release'
        package(self.out, dest, self.root / 'scan')
        restored = self.root / 'restored'
        self.assertEqual(restore(restored, dest, TAG, verify, summaries)['trty'], f'Release {TAG}')
        self.assertEqual(TreatyCheckpoint(restored).outcomes('1')['ko'], failure)

        summary, outputs = self.root / 'summary', self.root / 'outputs'
        env = {'GITHUB_STEP_SUMMARY': str(summary), 'GITHUB_OUTPUT': str(outputs),
               'COLLECT_KST_DAY': sunday.date().isoformat()}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(main(['check-work', '--out', str(restored)]), 0)
            self.assertFalse(outputs.exists())
            report(restored)
        self.assertIn('TREATY_KO_FAILED REQUEST_FAILED_AFTER_RETRIES 1', summary.read_text())
        _, requests = self.run_collect([treaty('1', '한글')], current=sunday, out=restored)
        self.assertEqual([r['chrClsCd'] for r in requests], [LANGUAGES['ko']])
        self.assertEqual(TreatyCheckpoint(restored).outcomes('1'), {})

    def test_korean_failures_switch_to_weekly(self):
        thursday = SATURDAY - timedelta(days=2)
        invalid = {ROOT: {'조약내용': {}}}
        self.run_collect([*query_responses(['1']), invalid, treaty('1', 'English'),
                          listing('expc', []), listing('detc', [])], current=thursday)
        self.run_collect([invalid], current=thursday + timedelta(days=1))
        self.run_collect([*query_responses(['1']), invalid])
        cp = TreatyCheckpoint(self.out)
        self.assertEqual(cp.outcomes('1')['ko']['consecutive'], 3)
        self.assertTrue(cp.outcomes('1')['ko']['weekly'])
        retry = SATURDAY + timedelta(days=7)
        self.assertEqual(cp.next_work_day(SATURDAY.date()), retry.date())
        self.assertEqual(next_work_day(self.out, SATURDAY.date()), SATURDAY.date())
        self.assertEqual(self.run_collect([], current=retry - timedelta(days=1)), ('DETAILS_ATTEMPTED', []))
        _, requests = self.run_collect([*query_responses(['1']), treaty('1', '한글')], current=retry)
        self.assertEqual([r['chrClsCd'] for r in requests if 'chrClsCd' in r], [LANGUAGES['ko']])

    def test_legacy_korean_failure_is_due_now_with_budget_and_privacy_preserved(self):
        self.run_collect([*query_responses(['1']), {ROOT: {}}, treaty('1', 'English'),
                          listing('expc', []), listing('detc', [])])
        cp = TreatyCheckpoint(self.out)
        legacy = {'status': 'FAILED', 'keys': []}
        cp.record('1', 'ko', legacy)
        sunday = SATURDAY + timedelta(days=1)
        self.assertEqual(next_work_day(self.out, sunday.date()), sunday.date())
        before = cp.errors_path.read_bytes()
        self.assertEqual(self.run_collect([], limit=0, current=sunday), ('DAILY_CALL_CAP', []))
        self.assertEqual(cp.errors_path.read_bytes(), before)
        summary = self.root / 'summary'
        with patch.dict(os.environ, {'GITHUB_STEP_SUMMARY': str(summary)}):
            report(self.out)
        self.assertIn('TREATY_KO_FAILED UNKNOWN 1', summary.read_text())
        phone = '010' + '-1234-' + '5678'
        _, requests = self.run_collect([treaty('1', phone)], current=sunday)
        cp = TreatyCheckpoint(self.out)
        self.assertEqual([r['chrClsCd'] for r in requests], [LANGUAGES['ko']])
        self.assertEqual(cp.statuses('1'), {'ko': 'EXCLUDED', 'en': 'WITHHELD'})
        self.assertFalse(cp.raw_path('1', 'en').exists())

    def test_invalid_korean_retry_metadata_is_rejected(self):
        self.run_collect([*query_responses(['1']), {ROOT: {}}, treaty('1', 'English'),
                          listing('expc', []), listing('detc', [])])
        cp = TreatyCheckpoint(self.out)
        failure = cp.outcomes('1')['ko']
        for bad in ({'reason': 'UNKNOWN_CODE'}, {'consecutive': 0}):
            with self.subTest(bad=bad):
                cp.record('1', 'ko', dict(failure, **bad))
                with self.assertRaisesRegex(ValueError, '^TREATY_CHECKPOINT_RETRY_INVALID$'):
                    TreatyCheckpoint(self.out)

    def test_legacy_multilateral_failures_retry_once_after_restore(self):
        self.run_collect([*query_responses(['1']), treaty('1', '한글'),
                          {MULTILATERAL_ROOT: {}}, listing('expc', []), listing('detc', [])])
        checkpoint = TreatyCheckpoint(self.out)
        checkpoint.record('1', 'en', {'status': 'FAILED', 'keys': [MULTILATERAL_ROOT]})
        dest = self.root / 'legacy'
        manifest = package(self.out, dest, self.root / 'legacy-scan')
        del manifest['targets']['trty']['unexpected_shapes']
        law.save(dest / 'manifest.json', manifest)
        after = SATURDAY.replace(day=6)
        invalid = {MULTILATERAL_ROOT: {'다른위치': '본문'}}
        for name, response, status in (
                ('success', treaty('1', 'English', root=MULTILATERAL_ROOT), 'SUCCESS'),
                ('failure', invalid, 'FAILED')):
            with self.subTest(status=status):
                out = self.root / name
                self.assertEqual(restore(out, dest, TAG, verify, summaries)['trty'], f'Release {TAG}')
                result, requests = self.run_collect([response], current=after, out=out)
                self.assertEqual(result, 'DETAILS_ATTEMPTED')
                self.assertEqual([(r['ID'], r['chrClsCd']) for r in requests], [('1', LANGUAGES['en'])])
                self.assertEqual(TreatyCheckpoint(out).statuses('1'), {'ko': 'SUCCESS', 'en': status})
                self.assertEqual(restore(out, dest, TAG, verify, summaries)['trty'], '캐시')
                self.assertEqual(self.run_collect([], current=after, out=out), ('DETAILS_ATTEMPTED', []))

                refreshed = self.root / f'{name}-refreshed'
                package(out, refreshed, self.root / f'{name}-scan')
                stale = self.root / f'{name}-stale'
                restore(stale, dest, TAG, verify, summaries)
                self.assertEqual(restore(stale, refreshed, TAG, verify, summaries)['trty'], f'Release {TAG}')
                self.assertEqual(self.run_collect([], current=after, out=stale), ('DETAILS_ATTEMPTED', []))

    def test_restore_preserves_privacy_exclusion_after_multilateral_retry(self):
        ids = [str(i) for i in range(1, 22)]
        self.run_collect([*query_responses(ids), treaty('1', '한글'), {MULTILATERAL_ROOT: {}},
                          *(treaty(sid, 'Text') for sid in ids[1:] for _ in LANGUAGES),
                          listing('expc', []), listing('detc', [])])
        checkpoint = TreatyCheckpoint(self.out)
        checkpoint.record('1', 'en', {'status': 'FAILED', 'keys': [MULTILATERAL_ROOT]})
        old = self.root / 'old'
        self.assertEqual(package(self.out, old, self.root / 'old-scan')['targets']['trty']['received'], 21)

        pii = treaty('1', 'user@example.invalid', root=MULTILATERAL_ROOT)
        result, requests = self.run_collect([pii], current=SATURDAY.replace(day=6))
        self.assertEqual(result, 'DETAILS_ATTEMPTED')
        self.assertEqual([(r['ID'], r['chrClsCd']) for r in requests], [('1', LANGUAGES['en'])])
        refreshed = self.root / 'refreshed'
        row = package(self.out, refreshed, self.root / 'new-scan')['targets']['trty']
        self.assertEqual((row['received'], row['excluded'], row['halted']), (20, 1, False))
        refreshed_tag = 'extra-20261206-r2-a1-partial'

        self.assertEqual(restore(self.out, old, TAG, verify, summaries)['trty'], '캐시')
        self.assert_privacy_outcomes(self.out)
        for legacy_failure in (True, False):
            with self.subTest(legacy_failure=legacy_failure):
                stale = self.root / f'stale-{legacy_failure}'
                self.assertEqual(restore(stale, old, TAG, verify, summaries)['trty'], f'Release {TAG}')
                if not legacy_failure:
                    # Compare privacy decisions directly when neither side has a retry left.
                    TreatyCheckpoint(stale).record('1', 'en', {'status': 'FAILED', 'keys': []})
                sources = restore(stale, refreshed, refreshed_tag, verify, summaries)
                self.assertEqual(sources['trty'], f'Release {refreshed_tag}')
                self.assert_privacy_outcomes(stale)

    def assert_privacy_outcomes(self, out):
        checkpoint = TreatyCheckpoint(out)
        self.assertEqual(checkpoint.statuses('1'), {'ko': 'WITHHELD', 'en': 'EXCLUDED'})
        for lang in LANGUAGES:
            self.assertFalse(checkpoint.raw_path('1', lang).exists())

    def test_cap_midnight_and_published_pending_language_resume(self):
        before = datetime(2026, 12, 5, 23, 59, tzinfo=law.KST)
        after = datetime(2026, 12, 6, 0, 0, tzinfo=law.KST)
        self.assertEqual(self.run_collect([*query_responses(['1']), treaty('1', '한글')],
                                          limit=7, current=before)[0], 'DAILY_CALL_CAP')
        self.assertEqual(self.run_collect([], limit=7, current=before), ('DAILY_CALL_CAP', []))
        folder = self.root / 'partial'
        manifest = package(self.out, folder, self.root / 'scan')
        self.assertFalse(manifest['complete'])
        self.assertNotIn('file', manifest['targets']['trty'])
        other = self.root / 'resumed'
        sources = restore(other, folder, TAG, verify, summaries)
        self.assertEqual(sources, {'trty': f'Release {TAG}', 'expc': '없음(처음)', 'detc': '없음(처음)'})
        self.assertEqual(restore(other, folder, TAG, verify, summaries)['trty'], '캐시')
        self.assertEqual(self.run_collect([], limit=7, current=before), ('DAILY_CALL_CAP', []))
        result, requests = self.run_collect([treaty('1', 'English'), listing('expc', []), listing('detc', [])],
                                            limit=3, current=after, out=other)
        self.assertEqual(result, 'DETAILS_ATTEMPTED')
        self.assertEqual(requests[0]['chrClsCd'], '010203')
        self.assertEqual(len(requests), 3)

    def test_reduction_needs_another_day(self):
        self.run_collect([*query_responses(['1', '2']), treaty('1', 'Text'), treaty('1', 'Text'),
                          treaty('2', 'Text'), treaty('2', 'Text'), listing('expc', []), listing('detc', [])])
        for day in (12, 12, 13):
            self.run_collect([treaty_list(['1']) for _ in QUERIES], current=SATURDAY.replace(day=day))
            self.assertEqual(len(TreatyCheckpoint(self.out).ids), 2 if day == 12 else 1)

    def test_empty_week(self):
        self.run_collect([*query_responses(['1']), treaty('1', 'Text'), treaty('1', 'Text'),
                          listing('expc', []), listing('detc', [])])
        for day in (12, 13, 14):
            self.run_collect([treaty_list([]) for _ in range(6)], current=SATURDAY.replace(day=day))
            self.assertEqual(set(TreatyCheckpoint(self.out).ids), {'1'})
            self.assertFalse(summaries(self.out)['trty']['complete'])

    def test_weekly_refresh_only_new_or_changed_dates_and_no_other_day_calls(self):
        self.run_collect([*query_responses(['1', '2', '3']),
                          *(treaty(sid, 'Text') for sid in ('1', '2', '3') for _ in LANGUAGES),
                          listing('expc', []), listing('detc', [])])
        sunday = SATURDAY.replace(day=6)
        self.assertEqual(self.run_collect([], current=sunday), ('DETAILS_ATTEMPTED', []))
        next_week = SATURDAY.replace(day=12)
        changed = treaty_list(['1', '2', '3', '4'], {'2': '20210101'})
        changed['TrtySearch']['Trty'][2]['관보게제일자'] = '20191230'
        result, requests = self.run_collect([changed, *query_responses()[1:],
                                            *(treaty(sid, 'Text') for sid in ('2', '3', '4') for _ in LANGUAGES)],
                                           current=next_week)
        self.assertEqual(result, 'DETAILS_ATTEMPTED')
        self.assertEqual([r['ID'] for r in requests if 'ID' in r], ['2', '2', '3', '3', '4', '4'])
        self.assertTrue(summaries(self.out)['trty']['complete'])
        self.assertEqual(self.run_collect([], current=next_week), ('DETAILS_ATTEMPTED', []))

    def test_exemption_filter_replays_pages_and_preserves_other_query_matches(self):
        first = treaty_list(['1', '3'], total=3)
        second = treaty_list(['4'], total=3)
        first['TrtySearch']['Trty'][0]['조약명'] = '관세 면세 협약'
        first['TrtySearch']['Trty'][1]['조약명'] = '전시품 면세통관 각서'
        second['TrtySearch']['Trty'][0]['조약명'] = '국제운수소득 상호면세 각서'
        monday = SATURDAY.replace(day=7)
        with patch('bblove_treaty_collect.PAGE_SIZE', 2):
            reason, _ = self.run_collect([*query_responses(['1'], [], [], [], ['2'])[:-1], first], limit=6)
            self.assertEqual(reason, 'DAILY_CALL_CAP')
            cp = TreatyCheckpoint(self.out)
            pending = cp.catalog['pending']['queries']['면세']
            self.assertEqual((pending['total'], list(pending['ids']), pending['filtered']), (3, ['1', '3'], ['1', '3']))
            pending['filtered'].append('9')
            with self.assertRaisesRegex(ValueError, 'TREATY_CHECKPOINT_LIST_INVALID'):
                cp.validate()
            reason, requests = self.run_collect([second,
                                                 *(treaty(sid, 'Text') for sid in ('1', '2', '4') for _ in LANGUAGES),
                                                 listing('expc', []), listing('detc', [])], current=monday)
        self.assertEqual(reason, 'DETAILS_ATTEMPTED')
        self.assertEqual((requests[0]['query'], requests[0]['page']), ('면세', '2'))
        self.assertEqual([r['ID'] for r in requests if 'ID' in r], ['1', '1', '2', '2', '4', '4'])
        cp = TreatyCheckpoint(self.out)
        self.assertEqual(cp.counts()['treaty_query_filtered'], {'면세': 1})
        self.assertEqual(cp.active['totals']['면세'], 3)

    def test_legacy_active_refreshes_now_and_keeps_four_completed_pending_queries(self):
        date = SATURDAY.date().isoformat()
        active = {'day': date, 'totals': dict.fromkeys(LEGACY_QUERIES, 0), 'ids': {}}
        monday = SATURDAY.replace(day=7)
        pending = {'day': monday.date().isoformat(),
                   'queries': {q: {'total': 0, 'ids': {}} for q in LEGACY_QUERIES}}
        for folder, unfinished in ((self.out, None), (self.root / 'old-pending', pending)):
            with self.subTest(pending=unfinished is not None):
                checkpoint = folder / 'trty/catalog.json'
                law.save(checkpoint, {'active': active, 'pending': unfinished})
                self.assertEqual(next_work_day(folder, monday.date()), monday.date())
                # The first request starts a new list on Monday or resumes the four old pages.
                reason, requests = self.run_collect([treaty_list(['1'])], limit=1,
                                                    current=monday, out=folder)
                self.assertEqual(reason, 'DAILY_CALL_CAP')
                first_query = '납세' if unfinished else QUERIES[0]
                self.assertEqual(requests[0]['query'], first_query)
                tuesday = monday + timedelta(days=1)
                reason, requests = self.run_collect([*query_responses()[QUERIES.index(first_query) + 1:],
                                                      treaty('1', 'Text'), treaty('1', 'Text'),
                                                      listing('expc', []), listing('detc', [])],
                                                     current=tuesday, out=folder)
                self.assertEqual(reason, 'DETAILS_ATTEMPTED')
                self.assertEqual(tuple(TreatyCheckpoint(folder).active['totals']), QUERIES)

    def test_same_day_legacy_migration_replaces_changed_detail_and_wins_on_resume(self):
        self.run_collect([*query_responses(['1']), treaty('1', 'Old'), treaty('1', 'Old'),
                          listing('expc', []), listing('detc', [])])
        cp = TreatyCheckpoint(self.out)
        cp.active['totals'] = {'이중과세': 1, **dict.fromkeys(LEGACY_QUERIES[1:], 0)}
        cp.active.pop('exemptions_filtered')
        cp.save_catalog()
        release = self.root / 'old'
        package(self.out, release, self.root / 'old-scan')
        self.assertEqual(next_work_day(self.out, SATURDAY.date()), SATURDAY.date())
        changed = treaty_list(['1'], {'1': '20210101'})
        reason, requests = self.run_collect([changed, *query_responses()[1:],
                                              treaty('1', 'New'), treaty('1', 'New')])
        self.assertEqual(reason, 'DETAILS_ATTEMPTED')
        self.assertEqual([r['ID'] for r in requests if 'ID' in r], ['1', '1'])
        self.assertEqual(restore(self.out, release, TAG, verify, summaries)['trty'], '캐시')
        self.assertEqual(TreatyCheckpoint(self.out).raw_path('1', 'ko').read_bytes(), raw_bytes(treaty('1', 'New')))

    def test_catalog_start_is_saved_when_ledger_is_already_full(self):
        saturday = SATURDAY.replace(day=12)
        sunday = SATURDAY.replace(day=13)
        for refresh in (False, True):
            with self.subTest(refresh=refresh):
                out = self.root / ('refresh' if refresh else 'initial')
                if refresh:
                    self.run_collect([*query_responses(['1']), treaty('1', 'Text'), treaty('1', 'Text'), listing('expc', []), listing('detc', [])], out=out)
                daily = law.DailyCalls(out, 1, filename='daily-calls-extra.json')
                with patch.object(law, 'now', return_value=saturday):
                    daily.reserve(consume=True)

                self.assertEqual(self.run_collect([], limit=1, current=saturday, out=out), ('DAILY_CALL_CAP', []))
                self.assertEqual(TreatyCheckpoint(out).catalog['pending'],
                                 {'day': saturday.date().isoformat(), 'queries': {}})

                answers = query_responses(['1'])
                if not refresh:
                    answers.extend((treaty('1', 'Text'), treaty('1', 'Text'), listing('expc', []), listing('detc', [])))
                result, requests = self.run_collect(answers, current=sunday, out=out)
                self.assertEqual(result, 'DETAILS_ATTEMPTED')
                self.assertEqual([request['query'] for request in requests if 'query' in request],
                                 list(QUERIES))
                self.assertEqual(TreatyCheckpoint(out).active['day'], saturday.date().isoformat())

    def test_bad_treaty_list_allows_other_targets_and_restarts_from_page_one(self):
        bad_pages = (treaty_list([], total=2), treaty_list(['1', '1']))
        for number, bad in enumerate(bad_pages):
            with self.subTest(bad=number):
                out = self.root / f'bad-{number}'
                result, requests = self.run_collect([
                    bad, listing('expc', ['1', '2']), detail('expc', '2')
                ], limit=3, out=out)
                self.assertEqual(result, 'DAILY_CALL_CAP')
                self.assertEqual([r['target'] for r in requests], ['trty', 'expc', 'expc'])
                dest = self.root / f'release-{number}'
                manifest = package(out, dest, self.root / f'scan-{number}')
                self.assertEqual(manifest['targets']['trty']['error'], 'TREATY_LIST_TOTAL_MISMATCH')
                self.assertFalse(manifest['targets']['trty']['complete'])
                self.assertEqual(manifest['targets']['expc']['count'], 1)
                path = self.root / f'summary-{number}'
                with patch.dict(os.environ, {'GITHUB_STEP_SUMMARY': str(path)}):
                    report(out)
                self.assertIn('trty 실패 · TREATY_LIST_TOTAL_MISMATCH', path.read_text())

                restored = self.root / f'restored-{number}'
                self.assertEqual(restore(restored, dest, TAG, verify, summaries)['trty'], f'Release {TAG}')
                result, requests = self.run_collect([*query_responses(['1']), treaty('1', 'Text'), treaty('1', 'Text'), detail('expc', '1'), listing('detc', [])],
                                                    current=SATURDAY.replace(day=6), out=restored)
                self.assertEqual(result, 'DETAILS_ATTEMPTED')
                self.assertEqual([(r['query'], r['page']) for r in requests if 'query' in r],
                                 [(query, '1') for query in QUERIES])
                self.assertNotIn('error', summaries(restored)['trty'])

    def test_treaty_failure_never_reports_exception_values(self):
        failures = ((ValueError('untrusted payload'), 'TREATY_COLLECTION_FAILED'),
                    (RecursionError('untrusted payload'), 'TREATY_RECURSION_ERROR'))
        for error, code in failures:
            with self.subTest(code=code), patch.object(TreatyCheckpoint, 'fetch_catalog', side_effect=error):
                result, requests = self.run_collect([listing('expc', []), listing('detc', [])])
                self.assertEqual(result, 'DETAILS_ATTEMPTED')
                self.assertEqual(summaries(self.out)['trty']['error'], code)

    def test_new_refresh_with_one_language_wins_over_complete_old_release(self):
        self.run_collect([*query_responses(['1', '2']),
                          *(treaty(sid, 'Old') for sid in ('1', '2') for _ in LANGUAGES),
                          listing('expc', []), listing('detc', [])])
        old = self.root / 'old'
        package(self.out, old, self.root / 'old-scan')
        changed = treaty_list(['1', '2'], {'2': '20210101'})
        result, requests = self.run_collect([changed, *query_responses()[1:], treaty('2', '새 내용')],
                                            limit=7, current=SATURDAY.replace(day=12))
        self.assertEqual(result, 'DAILY_CALL_CAP')
        self.assertEqual(requests[-1]['chrClsCd'], '010202')
        self.assertEqual(summaries(self.out)['trty']['received'], 1)
        self.assertEqual(restore(self.out, old, TAG, verify, summaries)['trty'], '캐시')
        result, requests = self.run_collect([treaty('2', 'New')], current=SATURDAY.replace(day=13))
        self.assertEqual(result, 'DETAILS_ATTEMPTED')
        self.assertEqual([(r['ID'], r['chrClsCd']) for r in requests], [('2', '010203')])

    def test_pending_refresh_and_restart_win_over_older_search_pages(self):
        self.run_collect([*query_responses([]), listing('expc', []), listing('detc', [])])
        old = self.root / 'old'
        package(self.out, old, self.root / 'old-scan')
        with patch('bblove_treaty_collect.PAGE_SIZE', 1):
            result, requests = self.run_collect([treaty_list(['1'], total=2)],
                                                limit=1, current=SATURDAY.replace(day=12))
            self.assertEqual(result, 'DAILY_CALL_CAP')
            self.assertEqual([r['target'] for r in requests], ['trty'])
            self.assertNotIn('error', summaries(self.out)['trty'])
            self.assertEqual(restore(self.out, old, TAG, verify, summaries)['trty'], '캐시')
            pending = self.root / 'pending'
            package(self.out, pending, self.root / 'pending-scan')
            result, requests = self.run_collect([treaty_list(['1'], total=2)], current=SATURDAY.replace(day=13))
            self.assertEqual(result, 'DETAILS_ATTEMPTED')
            self.assertEqual(requests[0]['page'], '2')
            self.assertEqual(summaries(self.out)['trty']['error'], 'TREATY_LIST_TOTAL_MISMATCH')
            self.assertEqual(restore(self.out, pending, TAG, verify, summaries)['trty'], '캐시')
            result, requests = self.run_collect(query_responses([]), current=SATURDAY.replace(day=14))
            self.assertEqual(result, 'DETAILS_ATTEMPTED')
            self.assertEqual([(r['query'], r['page']) for r in requests], [(query, '1') for query in QUERIES])

    def test_halt_only_treaty_above_five_percent(self):
        result, _ = self.run_collect([*query_responses(['1', '2']),
                                      treaty('1', '안전한 본문'), treaty('1', 'user&#64;example.invalid'),
                                      treaty('2', '한글'), treaty('2', 'English'),
                                      listing('expc', ['1']), detail('expc', '1'),
                                      listing('detc', ['1']), detail('detc', '1')])
        self.assertEqual(result, 'DETAILS_ATTEMPTED')
        dest = self.root / 'release'
        manifest = package(self.out, dest, self.root / 'scan')
        self.assertTrue(manifest['targets']['trty']['halted'])
        self.assertEqual(manifest['targets']['trty']['privacy_rules'], {'EMAIL': 1})
        self.assertEqual(manifest['targets']['trty']['excluded'], 1)
        self.assertFalse(TreatyCheckpoint(self.out).raw_path('1', 'ko').exists())
        self.assertEqual({p.name for p in dest.iterdir()}, {'expc.zip', 'detc.zip', 'manifest.json', 'resume.zip'})
        with zipfile.ZipFile(dest / 'resume.zip') as bundle:
            self.assertFalse(any(name.startswith('trty/') for name in bundle.namelist()))

    def test_release_and_cache_choose_more_per_target_and_bad_sha_prevents_collection(self):
        self.run_collect([*query_responses([]), listing('expc', ['1', '2']), detail('expc', '2')],
                         limit=8)
        folder = self.root / 'release'
        package(self.out, folder, self.root / 'scan')
        cache = self.root / 'cache'
        self.run_collect([*query_responses([]), listing('expc', ['1', '2']),
                          detail('expc', '2'), detail('expc', '1'), listing('detc', [])], out=cache)
        picked = restore(cache, folder, TAG, verify, summaries)
        self.assertEqual(picked, dict.fromkeys(('trty', 'expc', 'detc'), '캐시'))
        self.assertEqual(restore(cache, None, None, verify, summaries), picked)
        self.assertEqual(restore(self.root / 'empty', None, None, verify, summaries),
                         dict.fromkeys(('trty', 'expc', 'detc'), '없음(처음)'))
        (folder / 'expc.zip').write_bytes(b'tampered')
        with self.assertRaisesRegex(ValueError, 'EXTRA_RELEASE_CHECKSUM_INVALID'):
            restore(cache, folder, TAG, verify, summaries)
        path = self.root / 'summary'
        with patch.dict(os.environ, {'GITHUB_STEP_SUMMARY': str(path)}), patch(
                'collect_extra.download_and_restore', side_effect=ValueError('EXTRA_RELEASE_CHECKSUM_INVALID')), patch(
                'collect_extra.ExtraClient') as client, patch('builtins.print') as output:
            self.assertEqual(main(['resume', '--out', str(cache)]), 1)
        client.assert_not_called()
        output.assert_called_once_with('RESUME_SOURCE_INVALID')
        self.assertIn('RESUME_SOURCE_INVALID', path.read_text())

    def test_modern_partial_restores_all_three_targets_and_outcomes(self):
        self.run_collect([*query_responses(['1']), treaty('1', '한글'), treaty('1', 'English'),
                          listing('expc', ['1']), detail('expc', '1'),
                          listing('detc', ['1', '2', '3']), detail('detc', '3'),
                          detail('detc', '2', 전문='', 결정요지='', 판시사항='')], limit=13)
        folder = self.root / 'release'
        package(self.out, folder, self.root / 'scan')
        other = self.root / 'cache'
        self.run_collect(query_responses([]), limit=6, current=SATURDAY.replace(day=4), out=other)
        sources = restore(other, folder, TAG, verify, summaries)
        self.assertEqual(sources, dict.fromkeys(('trty', 'expc', 'detc'), f'Release {TAG}'))
        self.assertEqual(summaries(other), summaries(self.out))
        result, requests = self.run_collect([detail('detc', '1')], current=SATURDAY.replace(day=6), out=other)
        self.assertEqual(result, 'DETAILS_ATTEMPTED')
        self.assertEqual([(r['target'], r['ID']) for r in requests], [('detc', '1')])

    def test_legacy_partial_keeps_raw_without_second_detail_request(self):
        self.run_collect([*query_responses([]), listing('expc', ['1', '2']), detail('expc', '2')],
                         limit=8)
        folder = self.root / 'release'
        manifest = package(self.out, folder, self.root / 'scan')
        del manifest['resume'], manifest['targets']['trty']
        (folder / 'resume.zip').unlink()
        (folder / 'manifest.json').write_text(json.dumps(manifest))
        out = self.root / 'resume'
        self.assertEqual(restore(out, folder, TAG, verify, summaries)['expc'], f'Release {TAG}')
        # A second interruption before the legacy catalog can be rebuilt also preserves those bytes.
        staged = self.root / 'legacy-seed'
        package(out, staged, self.root / 'scan-legacy-seed')
        other = self.root / 'another'
        self.assertEqual(restore(other, staged, TAG, verify, summaries)['expc'], f'Release {TAG}')
        result, requests = self.run_collect([*query_responses([]), listing('expc', ['1', '2']),
                                            detail('expc', '1'), listing('detc', []), detail('expc', '2')], out=other)
        self.assertEqual(result, 'DETAILS_ATTEMPTED')
        self.assertEqual([r['ID'] for r in requests if 'ID' in r], ['1', '2'])

    def test_resume_discards_treaty_error_discovered_only_by_counts(self):
        self.run_collect([*query_responses(['1']), treaty('1', '한글'), treaty('1', 'English'),
                          listing('expc', []), listing('detc', [])])
        dest = self.root / 'release'
        package(self.out, dest, self.root / 'scan')
        clean = self.root / 'clean'
        restore(clean, dest, TAG, verify, summaries)
        cp = TreatyCheckpoint(self.out)
        law.save(cp.run_error_path, {'fixture': True})
        with self.assertRaisesRegex(ValueError, '^TREATY_RUN_ERROR_INVALID$'):
            TreatyCheckpoint(self.out).counts()
        sha = 'd' * 40
        with patch.dict(os.environ, {'GITHUB_SHA': sha}):
            sources = restore(self.out, dest, TAG, verify, summaries)
        self.assertEqual(sources['trty'], f'Release {TAG}')
        self.assertEqual(summaries(self.out)['trty'], summaries(clean)['trty'])
        self.assertFalse(cp.run_error_path.exists())
        self.assertEqual(json.loads((self.out / DISCARD_FILE).read_bytes()),
                         {'trty': {'sha': sha, 'count': 1}})

    def test_release_order_includes_incomplete_release(self):
        self.assertEqual(latest_release('law-20261205\t2026-12-06T00:00:00Z\n'
                                        'extra-20261204-r1-a1\t2026-12-04T00:00:00Z\n'
                                        f'{TAG}\t2026-12-05T00:00:00Z\n'), TAG)
