"""Offline regression checks for partial responses and mixed receipt dates."""
from datetime import date, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import test_extra_collect as extra
import test_treaty_collect as treaty
import test_admrul as rules
import bblove_admrul as adm
import bblove_extra_collect as ec
from collect_extra import is_complete, package, summaries, verify
from extra_release_resume import restore


class ReviewIntegrity(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cache = self.root / 'cache'
        self.remote = self.root / 'remote'
        self.release = self.root / 'release'

    @patch.object(adm, 'load_extra_titles', return_value=())
    def test_rule_keeps_supplement_until_nonempty_correction(self, _):
        row = rules.row(1)
        for day, text, expected in [('20261201', '원문', '원문'), ('20261215', None, '원문'),
                                    ('20261222', '정정', '정정')]:
            doc = rules.detail(row)
            if text:
                doc['AdmRulService']['부칙'] = {'부칙내용': text}
            client = rules.Fake(rows=[row], details={row['행정규칙일련번호']: doc})
            self.assertTrue(adm.collect(client, self.cache, day))
            m = json.loads((self.cache/'manifest.json').read_bytes())
            entry = m['documents'][0]
            self.assertEqual(entry['status'], 'SUCCESS')
            saved = json.loads((self.cache/entry['path']).read_bytes())
            self.assertEqual(saved['AdmRulService']['부칙']['부칙내용'], expected)
            self.assertEqual(m['review']['failures'], {} if text else {'ADMRUL_BODY_LOSS': 1})

    def test_rule_sections(self):
        for key in ('조문내용', '부칙', '별표', '첨부파일'):
            old = {'AdmRulService': {key: '내용'}}
            for bad in ('  ', {}, [], {'내용': [' ']}, None, 1):
                with self.subTest(key=key, bad=bad), self.assertRaisesRegex(ValueError, 'ADMRUL_BODY_LOSS'):
                    adm.check_sections(old, {'AdmRulService': {key: bad}})
            with self.assertRaisesRegex(ValueError, 'ADMRUL_BODY_LOSS'):
                adm.check_sections({'AdmRulService': {key: 1}}, old)

    def seed(self, out, target, dates):
        cp = ec.Checkpoint(out, target)
        cp.ids = dict.fromkeys(dates)
        cp.total = len(dates)
        cp.page = 2
        cp.save_catalog()
        review = ec.Review(cp.out, date(2026, 12, 31))
        for sid, day in dates.items():
            if day:
                review.dates[sid] = day
            doc = extra.detail(target, sid)
            doc[ec.SCHEMAS[target].detail_root][ec.SCHEMAS[target].body[0]] = out.name
            extra.law.save(cp.raw_path(sid), doc)
        review.save()

    def merge(self):
        package(self.remote, self.release, self.root/'scan')
        with patch.object(extra.law.Client, 'get', side_effect=AssertionError('unexpected request')):
            return restore(self.cache, self.release, treaty.TAG, verify, summaries)

    def test_independent_reviews_with_different_catalog_winners(self):
        early, late = '2026-12-01', '2026-12-29'
        for target in ec.SCHEMAS:
            self.seed(self.cache, target, {'1': early, '2': late, '3': late, '4': None})
            remote = {'1': late, '2': early, '3': late, '4': late}
            if target == 'detc':
                remote['5'] = early
            self.seed(self.remote, target, remote)
        extra.law.save(self.cache/'unpublished.json', True)
        self.merge()
        self.assertTrue((self.cache/'unpublished.json').is_file())
        for target in ec.SCHEMAS:
            cp = ec.Checkpoint(self.cache, target)
            dates = json.loads((cp.out/'review.json').read_bytes())['dates']
            self.assertEqual(len(cp.ids), 5 if target == 'detc' else 4)
            for sid in cp.ids:
                from_release = sid == '1' or (target == 'detc' and sid in ('4', '5'))
                folder = self.remote if from_release else self.cache
                body = cp.read(sid)[1]['body']
                self.assertEqual(body[ec.SCHEMAS[target].body[0]], folder.name)
            self.assertEqual([dates[k] for k in ('1', '2', '3')], [late] * 3)

    def test_treaty_languages_and_equal_dates(self):
        early, late = '2026-12-05', '2027-01-02'
        for out in (self.cache, self.remote):
            cp = treaty.TreatyCheckpoint(out)
            cp.ids = {'1': ['20200101', '20191231', '양자', early]}
            cp.catalog['active'] = dict(day=early, ids=cp.ids, totals=dict.fromkeys(treaty.QUERIES, 1))
            cp.save_catalog()
            review = ec.Review(cp.out, date.fromisoformat(late))
            for lang in treaty.LANGUAGES:
                path = cp.raw_path('1', lang)
                extra.law.save(path, treaty.treaty('1', out.name))
                review.dates[f'1/{path.name}'] = late if (out == self.remote) == (lang == 'ko') else early
            review.save()
        self.merge()
        cp = treaty.TreatyCheckpoint(self.cache)
        self.assertEqual(cp.read_language('1', 'ko')[1]['body'], 'remote')
        self.assertEqual(cp.read_language('1', 'en')[1]['body'], 'cache')
        self.assertEqual(set(json.loads((cp.out/'review.json').read_bytes())['dates'].values()), {late})
        before = {p: p.read_bytes() for p in cp.out.rglob('*.json')}
        restore(self.cache, self.release, treaty.TAG, verify, summaries)
        self.assertTrue(all(p.read_bytes() == raw for p, raw in before.items()))

    def test_deep_diagnostics_survive_reload_without_growth(self):
        target = 'expc'
        cp = ec.Checkpoint(self.cache, target)
        cp.ids = dict.fromkeys(map(str, range(1, 101)))
        cp.total, cp.page = 100, 2
        cp.save_catalog()
        schema = ec.SCHEMAS[target]
        first = extra.listing(target, list(cp.ids), 102)
        second = extra.listing(target, ['101', '102'], 102)
        invalid, missing = second[schema.list_root][schema.rows]
        invalid[schema.serial] = 'invalid'
        missing[schema.title] = ''
        missing[schema.list_date] = '19.1.1'
        class Pages:
            def get(self, endpoint, params, **kwargs):
                return (first if params['page'] == 1 else second), None
        for n in range(3):
            invalid.update(id=n)
            invalid[schema.title] = str(n)
            cp = ec.Checkpoint(self.cache, target)
            cp.refresh_catalog(Pages(), extra.TODAY + timedelta(days=n))
            row = cp.counts()
            self.assertEqual((row['total'], row['list_serial_invalid'], row['list_row_invalid']), (102, 1, 1))
            self.assertFalse(is_complete(row, False))
            self.assertEqual(row['list_date_invalid'], 1)
            self.assertEqual(sum(row['list_date_shapes'].values()), 1)

    def test_review_protects_readable_detail_dates(self):
        day = date(2026, 12, 31)
        for target in ('expc', 'detc'):
            field = ec.SCHEMAS[target].detail_date
            self.seed(self.cache, target, {'1': '2026-12-01'})
            cp = ec.Checkpoint(self.cache, target)
            before = cp.raw_path('1').read_bytes()

            class Client:
                def get(self, *args, **kwargs):
                    return None, extra.raw_bytes(extra.detail(target, '1', **{field: value}))

            value = '2026.13.40'
            ec.review_received(Client(), {target: cp}, day)
            self.assertEqual(cp.raw_path('1').read_bytes(), before)
            self.assertEqual(ec.Review(cp.out, day).state['failures'], {'BODY_LOSS': 1})
            value = '20261102'
            ec.review_received(Client(), {target: cp}, day + timedelta(days=28))
            self.assertEqual(cp.read('1')[1]['date'], '2026-11-02')

    def test_treaty_metadata_loss_records_check_date(self):
        cp = treaty.TreatyCheckpoint(self.cache)
        cp.ids = {'1': ['20200101', '20191231', '양자', '2026-12-05']}
        path = cp.raw_path('1', 'ko')
        original = treaty.treaty('1', 'body')
        original[treaty.ROOT]['조약기본정보'].update(발효일자='20200101', 관보게재일자='20191231')
        extra.law.save(path, original)
        before = path.read_bytes()
        key = f'1/{path.name}'
        day = date(2027, 1, 2)

        class Client:
            def get(self, *args, **kwargs):
                return None, json.dumps(response).encode()

        for block in ('조약기본정보', '추가정보'):
            for field in original[treaty.ROOT][block]:
                if field == '조약일련번호':
                    continue
                with self.subTest(field=field):
                    response = json.loads(before)
                    response[treaty.ROOT][block][field] = ' '
                    cp.review_received(Client(), day)
                    review = ec.Review(cp.out, day)
                    self.assertEqual(review.state['failures'], {'BODY_LOSS': 1})
                    self.assertEqual(review.dates[key], day.isoformat())
                    self.assertEqual(path.read_bytes(), before)
                    day += timedelta(weeks=4)

    def test_treaty_attachment_loss_records_check_date(self):
        cp = treaty.TreatyCheckpoint(self.cache)
        early = '2026-12-05'
        cp.ids = {'1': ['20200101', '20191231', '양자', early]}
        path = cp.raw_path('1', 'ko')
        files = {'첨부파일명': ['a.pdf'], '첨부파일링크': 'link'}
        extra.law.save(path, treaty.treaty('1', 'body', files))
        before = path.read_bytes()
        key = f'1/{path.name}'
        review = ec.Review(cp.out, date.fromisoformat(early))
        review.dates[key] = early
        review.save()

        class Client:
            def get(self, *args, **kwargs):
                return None, json.dumps(treaty.treaty('1', 'body', response)).encode()

        for week, response in enumerate((None, {'첨부파일명': 'a.pdf'}, dict(files, 첨부파일명=[' ']),
                                         dict(files, 첨부파일링크=['new', 1]), 42)):
            day = date(2027, 1, 2) + timedelta(weeks=4 * week)
            cp.review_received(Client(), day)
            cp.review_received(Client(), day)
            review = ec.Review(cp.out, day)
            self.assertEqual(review.state['failures'], {'BODY_LOSS': 1})
            self.assertEqual(review.dates[key], day.isoformat())
            self.assertNotIn('deferred', review.state)
            self.assertFalse(ec.Review(cp.out, day + timedelta(days=27)).due(key))
            self.assertEqual(path.read_bytes(), before)
        response = {'첨부파일명': 'b.pdf', '첨부파일링크': ['new']}
        day += timedelta(weeks=4)
        cp.review_received(Client(), day)
        self.assertEqual(ec.Review(cp.out, day).dates[key], day.isoformat())
        self.assertEqual(json.loads(path.read_bytes())[treaty.ROOT]['첨부파일'], response)

    def test_failed_receipt_install_rolls_back_original(self):
        self.seed(self.cache, 'expc', {'1': '2026-12-01'})
        self.seed(self.remote, 'expc', {'1': '2026-12-29'})
        package(self.remote, self.release, self.root/'scan')
        before = {p: p.read_bytes() for p in self.cache.rglob('*.json')}
        replace = Path.replace
        def fail_once(path, dest):
            if path.name == 'review.json' and dest == self.cache/'expc/review.json':
                raise OSError('interrupted')
            return replace(path, dest)
        with patch.object(Path, 'replace', fail_once), self.assertRaises(OSError):
            restore(self.cache, self.release, treaty.TAG, verify, summaries)
        self.assertTrue(all(p.read_bytes() == raw for p, raw in before.items()))
