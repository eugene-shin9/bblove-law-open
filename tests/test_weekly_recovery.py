import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / d) for d in ('scripts', 'src')]


class WeeklyTests(unittest.TestCase):
    def test_idle_restore(self):
        for name in ('law-all', 'admrul', 'mofe'):
            steps = yaml.safe_load((ROOT / f'.github/workflows/collect-{name}.yml').read_text())['jobs']['collect']['steps']
            restores = [s for s in steps if 'cache/restore' in s.get('uses', '') and 'schedule-' not in s['with']['key']]
            self.assertEqual(len(restores), 2)
            self.assertEqual(restores[0]['with'], restores[1]['with'])
            self.assertTrue(restores[0]['continue-on-error'])
            self.assertIn("== 'false'", restores[0]['if'])

    def test_recovery(self):
        import recover_weekly_cache as recovery
        import bblove_admrul as rules
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'auto/admrul'

            def download(folder, tag, name):
                with zipfile.ZipFile(folder / name, 'w') as archive:
                    if tag == 'bad':
                        archive.writestr('admrul/../escape', '')
                    archive.writestr('admrul/manifest.json', json.dumps(dict(
                        status='COMPLETE', schema=2, scope=rules.SCOPE, date='20261201', documents=[dict(id='1', status='SUCCESS')])))
                return folder / name

            with patch.object(recovery, 'download', download), patch.object(recovery, 'releases', return_value=['bad', 'old']):
                recovery.recover('admrul', out)
                self.assertEqual(rules.last_complete_count(out), 1)

    def test_compare(self):
        from recover_weekly_cache import compare
        m = dict(documents=[dict(id=1)], date='20261201', mode='full')
        ids = set(range(8))
        self.assertFalse(compare(m, ids))
        self.assertFalse(compare(m, ids))
        m['date'] = '20261202'
        self.assertTrue(compare(m, ids))

    def test_unsafe_paths(self):
        import recover_weekly_cache as recovery
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'asset.zip'
            for name in ('/admrul/file', 'admrul/../x', 'elsewhere/file', 'admrul/link'):
                with zipfile.ZipFile(path, 'w') as archive:
                    item = zipfile.ZipInfo(name)
                    if name.endswith('link'):
                        item.external_attr = 0o120777 << 16
                    archive.writestr(item, 'target')
                with self.assertRaisesRegex(ValueError, 'RECOVERY_PATH'):
                    recovery.unpack(path, 'admrul')

    def test_missing_release_fails_closed(self):
        import recover_weekly_cache as recovery
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'official-all'
            with patch.object(recovery, 'releases', return_value=['broken']), patch.object(
                    recovery, 'download', side_effect=ValueError):
                with self.assertRaisesRegex(ValueError, 'NO_VALID_WEEKLY_RELEASE'):
                    recovery.recover('law', out)
