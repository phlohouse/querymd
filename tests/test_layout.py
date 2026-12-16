"""Page layout: faceted charts keep per-panel widths and long text is the only table text that wraps."""

import importlib.util
import unittest


if any(importlib.util.find_spec(name) is None for name in ["querymd", "duckdb", "yaml"]):
    raise unittest.SkipTest("Report dependencies are optional; run uv sync first")

import querymd.render as reporter


ROWS = [{"query": "PERF-2", "stat": "p50", "ms": 80}, {"query": "PERF-2", "stat": "p95", "ms": 120}]


class LayoutTest(unittest.TestCase):
    def test_column_encoding_is_a_facet_without_a_whole_chart_width(self):
        spec = reporter.vega_lite_spec({"vega_lite": {
            "mark": "bar",
            "encoding": {"column": {"field": "stat"}, "x": {"field": "query"}, "y": {"field": "ms"}}}}, ROWS)
        self.assertTrue(reporter.is_composite(spec))
        self.assertNotIn("width", spec)

    def test_single_view_gets_a_default_width(self):
        spec = reporter.vega_lite_spec({"vega_lite": {
            "mark": "bar", "encoding": {"x": {"field": "query"}, "y": {"field": "ms"}}}}, ROWS)
        self.assertFalse(reporter.is_composite(spec))
        self.assertEqual(spec["width"], 720)

    def test_only_long_text_columns_wrap(self):
        rows = [{"batch": "BATCH-2026-0001", "note": "Seeding density was lower than planned after the feed change",
                 "ms": 80}]
        table = reporter.table_html(["batch", "note", "ms"], rows)
        self.assertIn("<td>BATCH-2026-0001</td>", table)
        self.assertIn("<td class='wrap'>Seeding density", table)
        self.assertIn("<td class='num'>80</td>", table)


if __name__ == "__main__":
    unittest.main()
