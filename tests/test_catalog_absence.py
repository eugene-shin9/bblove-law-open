import json
import tempfile
import unittest
from pathlib import Path

from test_precedent_d1 import FakeClient, DATE, PREC, LABOR_PREC, encoded
import bblove_precedent_collect as pc
import release_info


class CatalogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name)

    def run_day(self, client, date=DATE):
        pc.collect(client, self.out, date, incremental=date != DATE, reconcile=date != DATE)
        if date != DATE:
            pc.collect(client, self.out, date, incremental=True)
        m = json.loads((self.out/'manifest.json').read_text())
        pc.verify_cache(self.out, m)
        return m

    def test_missing_and_return(self):
        self.run_day(FakeClient(6))
        for day, missing in [('20261016', [1, 2]), ('20261017', [2, 3]), ('20261018', [2, 3])]:
            c = FakeClient(6)
            c.rows = [r for i, r in enumerate(c.rows, 1) if i not in missing]
            m = self.run_day(c, day)
            self.assertEqual({e['id']: e['absent_since'] for e in m['documents'] if 'absent_since' in e},
                             {'2': '20261016', str(missing[0] if day == '20261016' else 3): min(day, '20261017')})

    def test_control(self):
        c = FakeClient(detail=dict(PREC, 판시사항='a\0b'), extra_prec=[dict(LABOR_PREC, 사건명='\0')])
        m = self.run_day(c)
        self.assertEqual(m['documents'][0]['reason'], 'CONTROL_CHARACTER')
        self.assertIn('SKIPPED', [e['status'] for e in m['documents']])
        with self.assertRaisesRegex(ValueError, 'CONTROL_CHARACTER'):
            pc.listed(dict(PREC, 사건명='\0'), 'prec')
        pc.validated(PREC, dict(PREC, 판시사항='a\t\nb'), 'prec', 'detail')
        with self.assertRaises(ValueError):
            pc.fulltext_object(PREC, encoded(dict(PREC, 판례내용='a\0b')), DATE)

    def test_source(self):
        path = self.out/'manifest.json'
        path.write_text('{"excluded":[{}]}')
        info = release_info.build(self.out, path, 'mofe-interpretations-raw')
        self.assertEqual(info['excluded_count'], 1)
        self.assertIn('재정경제부', info['source'])

    def test_committee_mass_change(self):
        from test_committee_collect import ROW
        docs = [dict(id=sid, target='decc', row={}) for sid in ('900001', '900002')]
        (self.out/'page').write_bytes(encoded({'rows': [ROW]}))
        m = dict(incremental=dict(round=1), documents=docs,
                 pages=[dict(target='decc', round=1, path='page')])
        pc.finish_reconciliation(self.out, m, DATE, ['decc'])
        self.assertEqual(docs[1]['absent_since'], DATE)
        self.assertEqual(m['reconciliation']['mass_change'], 1)

    def test_refresh_preserves_success(self):
        old = self.run_day(FakeClient())['documents'][0]
        client = FakeClient(detail=dict(PREC, 판결요지='\0'))
        client.rows[0]['사건명'] += ' 변경'
        new = self.run_day(client, '20261016')['documents'][0]
        self.assertEqual((new['status'], new['sha256']), ('SUCCESS', old['sha256']))
        self.assertIn('refresh_row', new)
