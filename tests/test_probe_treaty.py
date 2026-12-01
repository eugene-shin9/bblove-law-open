import io
import json
from pathlib import Path
import sys
import unittest
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

from probe_treaty import EGRESS_ATTEMPTS, MAX_REQUESTS, Probe


class TreatyProbeTest(unittest.TestCase):
    def test_value_free_reports_counts_shapes_and_both_languages(self):
        requests = []

        def transport(request, timeout):
            params = parse_qs(urlsplit(request.full_url).query)
            requests.append(params)
            rows = [{'조약일련번호': '38383', '조약명': 'PRIVATE TREATY NAME', '발효일자': '2026.12.01'}]
            if 'ID' in params:
                doc = {'TrtyService': {'조약명_한글': 'HIDDEN TITLE', '조약명_영문': 'HIDDEN TITLE',
                                       '조약내용': '<a href="https://example.invalid/secret.pdf">secret</a>',
                                       'meta': {'level3': {'level4': {'level5': 'hidden'}}}}}
            else:
                doc = {'UnknownRoot': {'totalCnt': '37' if 'query' in params else '293', 'Trty': rows}}
            response = io.BytesIO(json.dumps(doc, ensure_ascii=False).encode())
            response.status = 200
            response.headers = {'Content-Type': 'application/json'}
            return response

        report = Probe('fixture-credential', transport, sleep=lambda _: None).run()
        self.assertIn('totalCnt · 293', report)
        self.assertIn('totalCnt · 37', report)
        self.assertIn('UnknownRoot.Trty', report)
        self.assertIn('9999.99.99', report)
        self.assertIn('HTML + 첨부 링크 가능', report)
        self.assertIn('TrtyService.조약명_영문', report)
        self.assertIn('level4', report)
        self.assertNotIn('level5', report)
        for value in ('38383', 'PRIVATE TREATY NAME', '2026.12.01', 'HIDDEN TITLE', 'secret.pdf', 'fixture-credential'):
            self.assertNotIn(value, report)
        self.assertEqual(requests[1]['query'], ['이중과세'])
        self.assertEqual(requests[2]['chrClsCd'], ['010202'])
        self.assertEqual(requests[3]['chrClsCd'], ['010203'])

    def test_request_limit_includes_retries_and_preflight_maximum(self):
        calls = []

        def transport(request, timeout):
            calls.append(1)
            raise HTTPError('', 503, 'DO NOT PRINT', {}, None)

        probe = Probe('fixture-credential', transport, sleep=lambda _: None)
        for _ in range(MAX_REQUESTS):
            probe.request('시험', 'lawSearch.do')
        self.assertEqual(len(calls) + EGRESS_ATTEMPTS, MAX_REQUESTS)
        self.assertIn('- 요청 상한 도달', probe.lines)
        self.assertNotIn('DO NOT PRINT', '\n'.join(probe.lines))


if __name__ == '__main__':
    unittest.main()
