"""Inline `{{ value:query.column }}` and `{{ param:name }}` references in the report text."""

import importlib.util
from pathlib import Path
import re
import tempfile
import unittest
import warnings


if any(importlib.util.find_spec(name) is None for name in ["querymd", "duckdb", "yaml"]):
    raise unittest.SkipTest("Report dependencies are optional; run uv sync first")

import yaml

import querymd.render as reporter


def prose(page: Path) -> str:
    """The rendered report body, without tags."""
    body = page.read_text(encoding="utf-8").split('<div class="content">')[1].split("<footer>")[0]
    return re.sub(r"<[^>]+>", " ", body)


class InlineTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.report = self.root / "report.md"
        self.output = self.root / "report.html"
        # These reports leave parameters unused on purpose; the test that checks warnings records them.
        silence = warnings.catch_warnings()
        silence.__enter__()
        self.addCleanup(silence.__exit__, None, None, None)
        warnings.simplefilter("ignore", reporter.UnusedDefinitionWarning)
        (self.root / "runs.csv").write_text(
            "batch,yield,started\nB001,0.812,2026-01-05\nB002,0.774,2026-01-19\nB003,0.903,2026-02-02\n",
            encoding="utf-8")
        self.config = {
            "parameters": {"batches": ["B001", "B002"], "since": "2026-01-01", "site": "Oxford"},
            "sources": {"runs": {"type": "csv", "path": "runs.csv"}},
            "queries": {
                "summary": "SELECT avg(yield) AS mean_yield, count(*) AS runs, max(started) AS latest "
                           "FROM runs WHERE batch IN (SELECT unnest($batches))",
                "all_runs": "SELECT batch, yield FROM runs ORDER BY batch",
            },
        }

    def build(self, body: str) -> Path:
        self.report.write_text("```report\n" + yaml.safe_dump(self.config) + "```\n\n" + body, encoding="utf-8")
        return reporter.build(self.report, self.output, {})

    def test_values_and_parameters_render_in_text_headings_lists_and_tables(self):
        page = self.build(
            "# Yield for {{ param:site }}\n\n"
            "Mean yield was {{ value:summary.mean_yield | .1% }} across {{ value:summary.runs }} runs "
            "of {{param:batches}}, the latest on {{ value:summary.latest | %d %B %Y }}.\n\n"
            "- Raw mean: {{ value:summary.mean_yield }}\n\n"
            "| Measure | Value |\n|---|---|\n| Mean | {{ value:summary.mean_yield \\| .3f }} |\n\n"
            "Literal: `{{ value:summary.runs }}`\n")
        text = prose(page)
        self.assertIn("Yield for Oxford", text)
        self.assertIn("Mean yield was 79.3% across 2 runs of B001, B002, the latest on 19 January 2026.", text)
        self.assertIn("Raw mean: 0.793", text)
        self.assertIn("0.793 ", text)
        self.assertIn("{{ value:summary.runs }}", text)

    def test_parameter_references_count_as_use(self):
        self.config["queries"]["summary"] = "SELECT count(*) AS runs FROM runs"
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            self.build("{{ param:site }} {{ param:batches }} {{ value:summary.runs }}\n")
        messages = [str(item.message) for item in caught if issubclass(item.category, reporter.UnusedDefinitionWarning)]
        self.assertEqual(len(messages), 1)
        self.assertIn("Parameter since", messages[0])

    def test_bad_references_stop_the_build_with_a_reason(self):
        cases = [
            ("{{ param:unknown }}", "Unknown parameter reference"),
            ("{{ param:site.name }}", "take no column"),
            ("{{ value:missing.x }}", "Unknown query in value reference"),
            ("{{ value:summary }}", "need a column"),
            ("{{ value:summary.yeild }}", "query summary has no column yeild; it returns mean_yield, runs, latest"),
            ("{{ value:all_runs.yield }}", "returns 3 rows; inline values need a query that returns exactly one row"),
            ("{{ value:summary.runs | .2% }}", None),
            ("{{ value:summary.latest | .2f }}", "format '.2f' cannot apply"),
        ]
        for body, message in cases:
            with self.subTest(body=body):
                if message is None:
                    self.assertIn("200.00%", prose(self.build(body + "\n")))
                    continue
                with self.assertRaisesRegex(ValueError, re.escape(message)):
                    self.build(body + "\n")
                with self.assertRaisesRegex(ValueError, re.escape(message)):
                    reporter.check(self.report, {})


if __name__ == "__main__":
    unittest.main()
