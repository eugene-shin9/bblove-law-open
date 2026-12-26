"""Box geometry from the public law collection Release dated 2026-11-24."""
from pathlib import Path
import unittest
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bblove_annex_assets import parse_table, structured_cell_count


FIXTURES = Path(__file__).parent / "fixtures"


class AnnexCellCountTests(unittest.TestCase):
    def test_fishing_page_break_preserves_the_row(self):
        raw = (FIXTURES / 'annex_fishing_table2.txt').read_text()
        result, reason = parse_table(raw)
        self.assertEqual(reason, 'accepted')
        table, = result['tables']
        self.assertEqual(structured_cell_count(table), 12)
        self.assertIn('가. 낚시터에 갖추어야 할 시설', table['rows'][2][1])
        self.assertIn('나. 수상시설물에 갖추어야 할 시', table['rows'][2][1])

    def test_corporate_tax_formula_is_a_single_cell(self):
        raw = (FIXTURES / 'annex_corporate_tax_table2.txt').read_text()
        result, reason = parse_table(raw)
        self.assertEqual(reason, 'accepted')
        self.assertEqual([structured_cell_count(table) for table in result['tables']], [15, 1])
        cell = result['tables'][1]['rows'][0][0]
        self.assertIn('365', cell)
        self.assertIn('직전 과세연도 사업일수', cell)

    def test_uncertain_continuation_stays_unstructured(self):
        raw = (FIXTURES / 'annex_fishing_table2.txt').read_text()
        # Shift the continuation's first internal wall so it cannot match the page above.
        before, boundary, after = raw.rpartition('│        │나. 수상시설물에 갖추어야 할 시')
        raw = before + boundary.replace('        ', '       ', 1) + after
        table, reason = parse_table(raw)
        self.assertIsNone(table)
        self.assertEqual(reason, 'ambiguous_page_boundary')

    def test_empty_band_cannot_be_omitted_by_the_segment_parser(self):
        raw = '\n'.join(['┌────┐', '│ 1  │', '├────┤', '├────┤', '│ 2  │', '└────┘'])
        self.assertEqual(parse_table(raw), (None, 'cell_count_mismatch'))
