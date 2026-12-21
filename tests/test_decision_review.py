from contextlib import redirect_stdout
from datetime import timedelta
import io
import json
import os
import unittest
from unittest.mock import patch

from test_extra_collect import (TODAY, RETRIES_EXHAUSTED, CREDENTIAL, Checkpoint,
                                DetailRun, PilotBlocked, SCHEMAS, detail, raw_bytes, law,
                                next_work_day, package, verify, restore, summaries, report,
                                run_collection)
import test_extra_collect
import bblove_extra_collect as extra

EMPTY = 'EXTRA_DETAIL_FIELDS_EMPTY'
BLANK = dict(전문='', 결정요지='', 판시사항='')


class Client:
    def __init__(self, answers):
        self.answers = answers
        self.ids = []

    def get(self, path, params, original):
        sid = params['ID']
        doc = self.answers(sid)
        self.ids.append(sid)
        if isinstance(doc, Exception):
            raise doc
        return doc, raw_bytes(doc)


class Review(unittest.TestCase):
    setUp = test_extra_collect.Extra.setUp

    def legacy(self, n):
        cp = Checkpoint(self.out, 'detc')
        ids = list(map(str, range(1, n + 1)))
        law.save(cp.catalog_path, dict(ids=dict.fromkeys(ids), total=n, page=2, backfill=0))
        law.save(cp.errors_path, dict.fromkeys(ids, 'FAILED'))
        law.save(cp.detail_state_path, dict(
            retries={}, failed_reasons=dict.fromkeys(ids, EMPTY),
            checked={sid: (TODAY - timedelta(days=i % 2)).isoformat()
                     for i, sid in enumerate(ids) if i % 3},
            empty_attempts=dict.fromkeys(ids[:50], TODAY.isoformat())))
        return ids

    def fetch(self, answers, days=0):
        cp = Checkpoint(self.out, 'detc')
        day = TODAY + timedelta(days=days)
        run = DetailRun(empty_count=cp.prepare_rechecks(day))
        client = Client(answers)
        try:
            cp.fetch_details(client, day, run)
        except PilotBlocked as error:
            self.assertEqual(str(error), law.DAILY_CALL_CAP)
        run.finish(self.out, day)
        return client.ids

    def test_legacy_once_and_cooldown(self):
        ids = self.legacy(60)
        def answer(sid):
            if sid == '1':
                return detail('detc', sid, **BLANK)
            return detail('detc', sid, 전문='', 결정요지='' if sid == '2' else '요지')
        self.assertCountEqual(self.fetch(answer), ids)
        cp = Checkpoint(self.out, 'detc')
        for mapping in (cp.errors, cp.failed_reasons, cp.checked):
            self.assertEqual(list(mapping), ['1'])
        for sid in ('2', '3'):
            self.assertEqual(cp.raw_path(sid).read_bytes(), raw_bytes(answer(sid)))
        self.assertEqual(cp.failed_reasons['1'], EMPTY)
        self.assertEqual(self.fetch(answer), [])
        self.assertEqual(self.fetch(answer, 89), [])
        self.assertEqual(self.fetch(answer, 90), ['1'])

    def test_budget_resume(self):
        ids = self.legacy(60)
        def limited(sid):
            if sid == '33':
                raise PilotBlocked(law.DAILY_CALL_CAP)
            return detail('detc', sid, **BLANK)
        for target in SCHEMAS:
            cp = Checkpoint(self.out, target)
            if target == 'expc':
                cp.total = 0
            cp.scan_day = cp.refresh['catalog_checked'] = TODAY.isoformat()
            cp.save_catalog()
        first = self.fetch(limited)
        with patch('bblove_treaty_collect.TreatyCheckpoint.next_work_day', return_value=TODAY + timedelta(days=2)):
            self.assertEqual(next_work_day(self.out, TODAY), TODAY)
        second = self.fetch(lambda sid: detail('detc', sid))
        self.assertEqual(second[0], '33')
        self.assertCountEqual(first + second, ids)
        with patch('bblove_treaty_collect.TreatyCheckpoint.next_work_day', return_value=TODAY + timedelta(days=2)):
            self.assertGreater(next_work_day(self.out, TODAY), TODAY)

    def test_invalid_review_state(self):
        self.legacy(2)
        cp = Checkpoint(self.out, 'detc')
        for bad in ({'1': 1}, {'3': True}, []):
            law.save(cp.detail_state_path, dict(cp.detail_state(), pending_review=bad))
            with self.assertRaisesRegex(ValueError, 'EXTRA_CHECKPOINT_INVALID'):
                Checkpoint(self.out, 'detc')

    def test_outage_then_partial(self):
        ids = self.legacy(13)
        fail = ValueError(RETRIES_EXHAUSTED)
        self.assertEqual(len(self.fetch(lambda sid: fail)), 10)
        cp = Checkpoint(self.out, 'detc')
        self.assertCountEqual(cp.pending_review, ids)
        self.assertEqual(set(cp.failed_reasons.values()), {EMPTY})
        ok = lambda sid: detail('detc', sid)
        self.assertEqual(len(self.fetch(lambda sid: ok(sid) if sid == '13' else fail)), 11)
        self.assertEqual(self.fetch(ok), ['2', '1'])
        self.assertEqual(self.fetch(ok, 29), [])
        self.assertEqual(len(self.fetch(ok, 30)), 10)

    def roundtrip(self, name):
        dest = self.root / name
        self.assertEqual(package(self.out, dest, self.root / (name + '-scan')), verify(dest))
        other = self.root / (name + '-restored')
        restore(other, dest, 'fixture', verify, summaries)
        self.assertEqual(summaries(other), summaries(self.out))
        self.out = other

    def test_old_bundle_and_interrupted_raw(self):
        self.legacy(2)
        original = Checkpoint.detail_state
        def old(cp):
            state = original(cp)
            state.pop('pending_review', None)
            return state
        with patch.object(Checkpoint, 'detail_state', old):
            self.roundtrip('old')
        with patch.object(Checkpoint, 'save_outcomes', side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.fetch(lambda sid: detail('detc', sid, 전문=''))
        self.assertEqual(Checkpoint(self.out, 'detc').counts()['received'], 1)
        self.roundtrip('new')
        self.assertEqual(self.fetch(lambda sid: detail('detc', sid)), ['1'])

    def test_shapes_on_error(self):
        self.legacy(8)
        variants = [{}, {'전문': ''}, {'전문': '', '결정요지': ''}, BLANK, {'사건번호': ''},
                    {'전문': None}, {'전문': 'user@example.invalid'}]
        def collect(client, out, day, **kwargs):
            run = DetailRun(results=kwargs['results'])
            Checkpoint(out, 'detc').fetch_details(client, day, run)
            raise RuntimeError
        client = Client(lambda sid: ValueError(RETRIES_EXHAUSTED) if sid == '8'
                        else detail('detc', sid, **variants[int(sid)-1]))
        summary = self.root / 'summary'
        stream = io.StringIO()
        with patch.dict(os.environ, LAW_OC=CREDENTIAL, GITHUB_STEP_SUMMARY=str(summary)), patch(
                'collect_extra.collector_daily_calls', return_value=law.DailyCalls(self.out, 100)), patch(
                'collect_extra.ExtraClient', return_value=client), patch(
                'collect_extra.collect', collect), redirect_stdout(stream), self.assertRaises(RuntimeError):
            run_collection(self.out, 10, {})
        line, = stream.getvalue().splitlines()
        self.assertTrue(line.startswith('EXTRA_RECHECK_SHAPES '))
        shapes = json.loads(line.split(' ', 1)[1])
        self.assertEqual(shapes['detc'].pop('short'), 2)
        self.assertEqual(list(shapes['detc'].values()), [1]*8)
        self.assertEqual(set(shapes['expc'].values()), {0})
        self.assertNotIn('본문', line)
        self.assertIn('다시 확인 8건 → 받음 3(그중 헌재 전문 없음 2) / 내용 전혀 없음 1 / 제목·사건번호 빔 1 / '
                      '요청 실패 1 / 그 밖 실패 1 / 개인정보 제외 1', summary.read_text())

    def test_report_breakdown(self):
        rows = summaries(self.out)
        for target in SCHEMAS:
            rows[target].update(failed=3, failed_reasons={EMPTY: 1, RETRIES_EXHAUSTED: 1, 'other': 1})
            with self.assertRaisesRegex(ValueError, EMPTY):
                extra.normalize(detail(target, '1', **dict.fromkeys(SCHEMAS[target].body, '')), target, '1')
        rows['trty'].update(failed=1, total=1, listed=1, remaining=0)
        summary = self.root / 'summary'
        with patch.dict(os.environ, GITHUB_STEP_SUMMARY=str(summary)), patch('collect_extra.summaries', return_value=rows):
            report(self.out)
        self.assertIn('- trty · 목록 1/1 · 받은 0 · 남은 0 · 실패 1 · 개인정보 제외 0\n', summary.read_text())
        self.assertEqual(summary.read_text().count('실패 3(빈 칸 1 · 요청 실패 1 · 그 밖 1)'), 2)
