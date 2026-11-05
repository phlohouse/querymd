"""Run with the report renderer's dependencies; see README.md."""

import base64
import csv
import importlib.util
import io
import json
from pathlib import Path
import re
import tempfile
import unittest

if any(importlib.util.find_spec(name) is None for name in ["querymd", "duckdb", "altair", "vl_convert", "yaml", "markdown_it"]):
    raise unittest.SkipTest("Report dependencies are optional; run uv sync and uv run python -m unittest discover -s tests -v")

import duckdb
import yaml


import querymd.render as reporter


def attachment(page: Path, name: str) -> bytes:
    match = re.search(r'href="data:[^"]*;base64,([^\"]*)" download="' + re.escape(name) + '"',
                      page.read_text(encoding="utf-8"))
    if not match:
        raise AssertionError(f"Missing embedded download: {name}")
    return base64.b64decode(match[1])


class ReportTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.report = self.root / "report.md"
        self.output = self.root / "report.html"
        (self.root / "events.csv").write_text(
            "group_id,channel,responses,errors\nA,1,10,2\nA,2,0,0\nB,1,5,1\n", encoding="utf-8")
        self.config = {
            "title": "Channel test",
            "parameters": {"group_id": "A"},
            "sources": {"events": {"type": "csv", "path": "events.csv"}},
            "queries": {"channels": "SELECT channel, responses, errors, "
                        "100.0 * errors / nullif(responses, 0) AS error_pct "
                        "FROM events WHERE group_id = $group_id ORDER BY channel"},
            "charts": {"errors": {"query": "channels", "type": "bar", "x": "channel:O", "y": "error_pct:Q"}},
        }

    def write_report(self, body="# Channel test\n\n{{ chart:errors }}\n\n{{ table:channels }}\n"):
        self.report.write_text("```report\n" + yaml.safe_dump(self.config) + "```\n\n" + body, encoding="utf-8")

    def test_dark_chart_preserves_data_and_series_colours_with_readable_labels(self):
        settings = self.config["charts"]["errors"] | {"series": "channel:N"}
        rows = [{"channel": 1, "error_pct": 20.0}]
        light = reporter.chart_spec(settings, list(rows[0]), rows)
        dark = reporter.chart_spec(settings, list(rows[0]), rows, dark=True)
        self.assertEqual(light["data"], dark["data"])
        self.assertEqual(light["encoding"]["y"], dark["encoding"]["y"])
        self.assertEqual(light["config"]["background"], "white")
        self.assertEqual(dark["config"]["background"], "#1B1B1B")
        self.assertEqual(dark["encoding"]["color"]["scale"], light["encoding"]["color"]["scale"])

        def luminance(colour):
            channels = [int(colour[index:index + 2], 16) / 255 for index in (1, 3, 5)]
            linear = [c / 12.92 if c <= .04045 else ((c + .055) / 1.055) ** 2.4 for c in channels]
            return sum(c * weight for c, weight in zip(linear, [.2126, .7152, .0722]))

        background = luminance(dark["config"]["background"])
        for colour in [dark["config"]["axis"]["labelColor"], dark["config"]["title"]["color"]]:
            self.assertGreaterEqual((luminance(colour) + .05) / (background + .05), 4.5)

    def test_render_exports_parameters_nulls_and_offline_assets(self):
        self.write_report()
        source = (self.root / "events.csv").read_bytes()
        page = reporter.build(self.report, self.output, {})
        content = page.read_text(encoding="utf-8")
        self.assertIn("<svg", content)
        self.assertIn("Query and data", content)
        self.assertNotIn("has not been reviewed", content)
        self.assertNotIn("{{ chart:", content)
        self.assertIn('src="data:text/javascript;base64,', content)
        self.assertIn('url("data:font/woff2;base64,', content)
        self.assertTrue(attachment(page, "errors.png").startswith(b"\x89PNG"))
        self.assertEqual({path.name for path in self.root.iterdir()}, {"report.md", "events.csv", "report.html"})
        rows = list(csv.DictReader(io.StringIO(attachment(page, "channels.csv").decode())))
        self.assertEqual(rows[0]["error_pct"], "20.0")
        self.assertEqual(rows[1]["error_pct"], "")
        provenance = json.loads(attachment(page, "provenance.json"))
        self.assertIn("sha256", provenance["sources"]["events"])
        self.assertEqual(source, (self.root / "events.csv").read_bytes())
        reporter.build(self.report, self.output, {"group_id": "A' OR 1=1 --"})
        self.assertEqual(list(csv.DictReader(io.StringIO(attachment(page, "channels.csv").decode()))), [])
        self.assertIn("No observations", page.read_text(encoding="utf-8"))

    def test_failure_preserves_previous_report_and_authored_text(self):
        self.write_report()
        page = reporter.build(self.report, self.output, {})
        previous = page.read_bytes()
        self.config["charts"]["errors"]["y"] = "misspelt:Q"
        self.write_report()
        authored = self.report.read_bytes()
        with self.assertRaisesRegex(ValueError, "Invalid chart field"):
            reporter.build(self.report, self.output, {})
        self.assertEqual(previous, page.read_bytes())
        self.assertEqual(authored, self.report.read_bytes())
        with self.assertRaisesRegex(ValueError, "Unknown report parameters"):
            reporter.build(self.report, self.output, {"group_typo": "B"})

    def test_read_only_database_and_query_restrictions(self):
        database = self.root / "history's.duckdb"
        with duckdb.connect(str(database)) as connection:
            connection.execute("CREATE TABLE events AS SELECT 12 AS responses")
        self.config["sources"] = {"history": {"type": "duckdb", "path": database.name}}
        self.config["queries"] = {"channels": "SELECT responses FROM history.events"}
        self.config["charts"] = {}
        self.write_report("# Database\n\n{{ table:channels }}\n")
        before = database.read_bytes()
        reporter.build(self.report, self.output, {})
        self.assertEqual(before, database.read_bytes())
        with duckdb.connect() as connection:
            reporter.load_sources(connection, self.config["sources"], self.root)
            for sql in ["DELETE FROM history.events", "SELECT 1; SELECT 2", "COPY (SELECT 1) TO 'out.csv'"]:
                with self.subTest(sql=sql), self.assertRaisesRegex(ValueError, "one SELECT"):
                    reporter.query_rows(connection, sql, {})
            with self.assertRaises(duckdb.Error):
                reporter.query_rows(connection, "SELECT * FROM read_csv('events.csv')", {})
            with self.assertRaises(duckdb.Error):
                connection.execute("INSERT INTO history.events VALUES (999)")
            with self.assertRaisesRegex(ValueError, "Missing query parameters"):
                reporter.query_rows(connection, "SELECT $absent", {})

    def test_snapshot_fingerprint_and_literal_code(self):
        self.config["charts"] = {}
        self.write_report("# Test\n\n```text\n{{ chart:example }}\n```\n\n`{{ table:example }}`\n")
        page = reporter.build(self.report, self.output, {})
        self.assertIn("{{ chart:example }}", page.read_text(encoding="utf-8"))
        provenance = json.loads(attachment(page, "provenance.json"))
        reporter.build(self.report, self.output, {"group_id": "B"})
        changed = json.loads(attachment(page, "provenance.json"))
        self.assertNotEqual(provenance["snapshot"], changed["snapshot"])
        self.assertNotIn("has not been reviewed", page.read_text(encoding="utf-8"))

    def test_bad_references_and_unmanaged_output_are_errors(self):
        self.config["charts"] = {}
        self.write_report("{{ chart:missing }}\n")
        with self.assertRaisesRegex(ValueError, "Unknown chart reference"):
            reporter.build(self.report, self.output, {})
        self.assertFalse(self.output.exists())
        self.output.write_text("keep", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Refusing to replace"):
            reporter.build(self.report, self.output, {})
        self.assertEqual(self.output.read_text(encoding="utf-8"), "keep")

    def test_library_composition_overrides_paths_and_resolved_download(self):
        library = self.root / "library"
        library.mkdir()
        self.config["sources"]["events"]["path"] = "../events.csv"
        data = {key: self.config[key] for key in ["sources", "queries"]}
        charts = {"sources": self.config["sources"], "charts": self.config["charts"]}
        (library / "data.yml").write_text(yaml.safe_dump(data), encoding="utf-8")
        (library / "charts.yml").write_text(yaml.safe_dump(charts), encoding="utf-8")
        self.config = {"include": ["library/data.yml", "library/charts.yml"],
                       "parameters": {"group_id": "B"},
                       "charts": {"errors": {"title": "Selected group"}}}
        self.write_report()
        page = reporter.build(self.report, self.output, {})
        rows = list(csv.DictReader(io.StringIO(attachment(page, "channels.csv").decode())))
        self.assertEqual([row["responses"] for row in rows], ["5"])
        provenance = json.loads(attachment(page, "provenance.json"))
        self.assertEqual(len(provenance["definitions"]), 2)
        resolved = attachment(page, "resolved-report.md").decode()
        settings, body = reporter.parse_report(resolved)
        self.assertNotIn("include", settings)
        self.assertEqual(settings["charts"]["errors"]["title"], "Selected group")
        self.assertEqual(settings["charts"]["errors"]["y"], "error_pct:Q")
        self.assertEqual(settings["sources"]["events"]["path"], str(self.root / "events.csv"))
        (library / "data.yml").unlink()
        (library / "charts.yml").unlink()
        self.report.write_text(resolved, encoding="utf-8")
        reporter.build(self.report, self.output, {})
        self.assertEqual(rows, list(csv.DictReader(io.StringIO(attachment(page, "channels.csv").decode()))))

    def test_library_query_override_and_definition_hash(self):
        block = self.root / "channels.yml"
        self.config["sources"]["events"]["path"] = "unavailable-default.csv"
        block.write_text(yaml.safe_dump(self.config), encoding="utf-8")
        self.config = {"include": ["channels.yml"],
                       "sources": {"events": {"path": "events.csv"}},
                       "queries": {"channels": "SELECT 9 AS channel, 8 AS responses, 2 AS errors, 25 AS error_pct"}}
        self.write_report()
        page = reporter.build(self.report, self.output, {})
        rows = list(csv.DictReader(io.StringIO(attachment(page, "channels.csv").decode())))
        self.assertEqual(rows[0]["channel"], "9")
        before = json.loads(attachment(page, "provenance.json"))
        block.write_text(block.read_text(encoding="utf-8") + "\n# Library revision\n", encoding="utf-8")
        reporter.build(self.report, self.output, {})
        after = json.loads(attachment(page, "provenance.json"))
        self.assertNotEqual(before["definitions"], after["definitions"])
        self.assertNotEqual(before["snapshot"], after["snapshot"])

    def test_library_conflicts_missing_files_and_nested_includes(self):
        one = self.root / "one.yml"
        two = self.root / "two.yml"
        one.write_text("queries:\n  same: SELECT 1\n", encoding="utf-8")
        two.write_text("queries:\n  same: SELECT 2\n", encoding="utf-8")
        self.config["include"] = ["one.yml", "two.yml"]
        self.write_report()
        with self.assertRaisesRegex(ValueError, "Conflicting queries.same"):
            reporter.build(self.report, self.output, {})
        self.config["include"] = ["missing.yml"]
        self.write_report()
        with self.assertRaises(FileNotFoundError):
            reporter.build(self.report, self.output, {})
        two.write_text("include: [one.yml]\n", encoding="utf-8")
        self.config["include"] = ["two.yml"]
        self.write_report()
        with self.assertRaisesRegex(ValueError, "cannot include other files"):
            reporter.build(self.report, self.output, {})


if __name__ == "__main__":
    unittest.main()
