"""Exercise the published archive with the normal offline consumer validator."""
import json
from pathlib import Path
import tarfile
import tempfile
import unittest

from test_precedent_d1 import DATE, PREC, FakeClient, collect, verify_cache
from collect_precedents import export_complete
from package_precedents import package


class SummaryReleaseTests(unittest.TestCase):
    def test_package_quarantines_mismatched_and_future_dated_details(self):
        for key, value in [('사건번호', '2099두99'), ('선고일자', '2099.01.01')]:
            with self.subTest(field=key), tempfile.TemporaryDirectory() as work:
                root = Path(work)
                source = root / 'precedent-collection'
                fixture = FakeClient(count=2)
                get = fixture.get

                def mixed(endpoint, params, **kwargs):
                    fixture.detail = dict(PREC, **{key: value}) if params.get('ID') == '1' else None
                    return get(endpoint, params, **kwargs)

                fixture.get = mixed
                self.assertFalse(collect(fixture, source, DATE))
                raw = (source / 'manifest.json').read_bytes()
                prior = json.loads(raw)
                failed = next(e for e in prior['documents'] if e['target'] == 'prec' and e['id'] == '1')
                self.assertEqual(failed['reason'], 'LIST_DETAIL_MISMATCH')
                self.assertTrue((source / failed['path']).is_file())
                (source / 'daily-calls-prec.json').write_text('{}')
                (source / 'daily-calls-prec.json.tmp').write_text('{}')

                dest = root / 'release'
                package(source, dest, 'precedent-summary-raw')
                extracted = root / 'verify'
                with tarfile.open(next(dest.glob('*.tar.gz.part-*'))) as archive:
                    archive.extractall(extracted, filter='data')
                extracted /= source.name
                manifest = (extracted / 'manifest.json').read_bytes()
                self.assertEqual(manifest, (dest / 'precedent-manifest.json').read_bytes())
                published = json.loads(manifest)
                verify_cache(extracted, published)
                expected = {k: v for k, v in failed.items() if k not in ('path', 'sha256')}
                self.assertIn(expected, published['documents'])
                self.assertFalse((extracted / failed['path']).exists())
                self.assertFalse(list(extracted.glob('daily-calls*')))
                self.assertEqual((source / 'manifest.json').read_bytes(), raw)
                self.assertTrue((source / failed['path']).is_file())

    def test_partial_export_filters_failed_detail_receipts(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            source = root / 'precedent-collection'
            class PausedListing(FakeClient):
                def get(self, endpoint, params, **kwargs):
                    if endpoint == 'lawSearch.do' and params['target'] == 'ttSpecialDecc':
                        from bblove_law_all import PilotBlocked
                        raise PilotBlocked('DAILY_CALL_CAP')
                    return super().get(endpoint, params, **kwargs)

            # Start with a valid completed collection, then mark the empty last catalog pending.
            self.assertFalse(collect(FakeClient(detail=dict(PREC, 선고일자='2099.01.01')), source, DATE))
            manifest_path = source / 'manifest.json'
            manifest = json.loads(manifest_path.read_bytes())
            final_page = manifest['pages'].pop()
            (source / final_page['path']).unlink()
            manifest['catalogs']['ttSpecialDecc'] = {'next_page': 1, 'complete': False}
            manifest_path.write_text(json.dumps(manifest))
            collect(PausedListing(), source, DATE)
            dest = root / 'export'
            self.assertEqual(export_complete(source, dest), ['prec', 'ntsCgmExpc'])
            exported = dest / source.name
            data = json.loads((exported / 'manifest.json').read_bytes())
            verify_cache(exported, data)
            self.assertFalse((exported / 'summaries/prec/1.json').exists())
