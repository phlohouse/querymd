"""Run with the report renderer's dependencies; see README.md."""

import base64
import csv
from datetime import date, datetime
import html
import importlib.util
import io
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import warnings


DEPENDENCIES = ["querymd", "duckdb", "altair", "vl_convert", "yaml", "markdown_it", "jsonschema"]
if any(importlib.util.find_spec(name) is None for name in DEPENDENCIES):
    raise unittest.SkipTest("Report dependencies are optional; "
                            "run uv sync and uv run python -m unittest discover -s tests -v")

import duckdb
import yaml

import querymd.render as reporter


def attachment(page: Path, name: str) -> bytes:
    match = re.search(r'href="data:[^",]*?(;base64)?,([^"]*)" download="' + re.escape(name) + '"',
                      page.read_text(encoding="utf-8"))
    if not match:
        raise AssertionError(f"Missing embedded download: {name}")
    if match[1]:
        return base64.b64decode(match[2])
    return urllib.parse.unquote_to_bytes(html.unescape(match[2]))


def embedded(page: Path, element_id: str) -> object:
    match = re.search(f'id="{element_id}">(.*?)</script>', page.read_text(encoding="utf-8"))
    if not match:
        raise AssertionError(f"Missing embedded JSON: {element_id}")
    return json.loads(match[1])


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
        self.assertEqual(light["config"]["background"], "#ffffff")
        self.assertEqual(dark["config"]["background"], "#161618")
        self.assertEqual(dark["encoding"]["color"]["scale"], light["encoding"]["color"]["scale"])

        def luminance(colour):
            channels = [int(colour[index:index + 2], 16) / 255 for index in (1, 3, 5)]
            linear = [c / 12.92 if c <= .04045 else ((c + .055) / 1.055) ** 2.4 for c in channels]
            return sum(c * weight for c, weight in zip(linear, [.2126, .7152, .0722], strict=True))

        for spec in (light, dark):
            background = luminance(spec["config"]["background"])
            for colour in [spec["config"]["axis"]["labelColor"], spec["config"]["title"]["color"],
                           spec["config"]["legend"]["labelColor"]]:
                lighter, darker = sorted([luminance(colour), background], reverse=True)
                self.assertGreaterEqual((lighter + .05) / (darker + .05), 4.5, colour)

    def test_explicit_error_bars_render_and_reject_invalid_bounds(self):
        import vl_convert

        settings = self.config["charts"]["errors"] | {
            "x": "group:N", "series": "channel:N", "y_lower": "lower:Q", "y_upper": "upper:Q",
        }
        rows = [{"group": "A", "channel": 1, "error_pct": 20.0, "lower": 10.0, "upper": 35.0},
                {"group": "A", "channel": 2, "error_pct": 0.0, "lower": None, "upper": None}]
        for kind in ["bar", "point", "line"]:
            for dark in [False, True]:
                spec = reporter.chart_spec(settings | {"type": kind}, list(rows[0]), rows, dark=dark)
                self.assertIn("<svg", vl_convert.vegalite_to_svg(spec))
                self.assertEqual(spec["config"]["style"]["errorbar"]["color"],
                                 "#ededee" if dark else "#171717")
                self.assertEqual(spec["layer"][1]["encoding"]["y2"]["field"], "upper")
                if kind == "bar":
                    self.assertEqual(spec["layer"][0]["encoding"]["xOffset"],
                                     spec["layer"][1]["encoding"]["xOffset"])
        for lower, upper in [(30, 10), (None, 30), (float("nan"), 30)]:
            with self.assertRaises(ValueError):
                reporter.chart_spec(settings, list(rows[0]), [rows[0] | {"lower": lower, "upper": upper}])
        with self.assertRaises(ValueError):
            reporter.chart_spec(settings | {"y_upper": "missing:Q"}, list(rows[0]), rows)
        self.config["queries"]["channels"] = (
            "SELECT 'A' AS group_id, 1 AS channel, 20.0 AS error_pct, 10.0 AS lower, 35.0 AS upper "
            "WHERE $group_id = 'A'")
        self.config["charts"]["errors"] = settings | {"x": "group_id:N"}
        self.write_report()
        reporter.build(self.report, self.output, {})
        with self.assertRaises(ValueError):
            reporter.chart_spec({"vega_lite": {"mark": "bar"}, "y_lower": "lower:Q"}, list(rows[0]), rows)

    def test_render_exports_parameters_nulls_and_offline_assets(self):
        self.write_report()
        source = (self.root / "events.csv").read_bytes()
        page = reporter.build(self.report, self.output, {})
        content = page.read_text(encoding="utf-8")
        self.assertIn("<svg", content)
        self.assertIn("Query and data", content)
        self.assertNotIn("has not been reviewed", content)
        self.assertNotIn("{{ chart:", content)
        self.assertNotIn('src="data:text/javascript;base64,', content)
        self.assertIn("vegaEmbed", content)
        self.assertIn('url("data:font/woff2;base64,', content)
        self.assertIn('data-export="png"', content)
        self.assertEqual(embedded(page, "chart-specs")["errors"]["data"], {"name": "channels"})
        self.assertEqual(len(embedded(page, "chart-data")["channels"]["values"]), 2)
        self.assertEqual(content.count('download="channels.csv"'), 1)
        self.assertEqual(content.count('data-download="channels"'), 2)
        self.assertEqual(content.split('<div class="content">')[1].split("<footer>")[0].count("<svg"), 1)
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

    def test_source_date_epoch_gives_identical_bytes_and_renderer_hash_covers_assets(self):
        self.write_report()
        environment = {**os.environ, "SOURCE_DATE_EPOCH": "1767225600"}
        command = [sys.executable, "-m", "querymd", str(self.report)]
        subprocess.run(command, env=environment, check=True, capture_output=True)
        first = self.output.read_bytes()
        subprocess.run(command, env=environment, check=True, capture_output=True)
        self.assertEqual(first, self.output.read_bytes())
        provenance = json.loads(attachment(self.output, "provenance.json"))
        self.assertEqual(provenance["built_at"], "2026-01-01T00:00:00+00:00")
        self.assertEqual(provenance["generator"], "querymd-v1")
        self.assertIn("assets/report.js", provenance["renderer_files"])
        self.assertIn("assets/report.css", provenance["renderer_files"])
        self.assertEqual(provenance["renderer_sha256"], reporter.renderer_digest()["sha256"])
        bad = subprocess.run(command, env={**environment, "SOURCE_DATE_EPOCH": "soon"}, capture_output=True, text=True)
        self.assertIn("SOURCE_DATE_EPOCH", bad.stderr)

    def test_reports_from_before_the_generator_rename_can_be_replaced(self):
        self.write_report()
        self.output.write_text('<!doctype html><meta name="generator" content="markdown-report-v1">', encoding="utf-8")
        reporter.build(self.report, self.output, {})
        self.assertIn('content="querymd-v1"', self.output.read_text(encoding="utf-8"))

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
        del self.config["parameters"]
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

    def test_include_base_dir_preserves_paths_watch_and_resolved_download(self):
        library = self.root / "shared/queries"
        (library / "data").mkdir(parents=True)
        library_data = library / "data/events.csv"
        library_data.write_text("responses,errors\n4,1\n", encoding="utf-8")
        library_evidence = library / "proof.txt"
        library_evidence.write_text("library evidence", encoding="utf-8")
        report_evidence = self.root / "proof.txt"
        report_evidence.write_text("report evidence", encoding="utf-8")
        definition = library / "counts.yml"
        definition.write_text(yaml.safe_dump({
            "sources": {"library_events": {"type": "csv", "path": "data/events.csv"}},
            "queries": {"library_counts": "SELECT responses, errors FROM library_events"},
            "evidence": ["proof.txt"],
        }), encoding="utf-8")
        self.config.update(base_dir="shared/queries", include=["counts.yml"], evidence=["proof.txt"])
        self.write_report()
        for directory in ["shared/queries", str(library)]:
            composed, definitions = reporter.compose_report(self.config | {"base_dir": directory}, self.root)
            self.assertEqual(definitions[0]["path"], str(definition))
            self.assertEqual(composed["sources"]["events"]["path"], str(self.root / "events.csv"))
            self.assertEqual(composed["sources"]["library_events"]["path"], str(library_data))
        self.assertEqual(reporter.watched_files(self.report, set()), {
            self.report, definition, self.root / "events.csv", library_data, library_evidence, report_evidence,
        })
        page = reporter.build(self.report, self.output, {})
        expected = attachment(page, "library_counts.csv")
        self.assertEqual(list(csv.DictReader(io.StringIO(expected.decode()))), [{"responses": "4", "errors": "1"}])
        resolved = attachment(page, "resolved-report.md").decode()
        config, _ = reporter.parse_report(resolved)
        self.assertNotIn("include", config)
        self.assertNotIn("base_dir", config)
        definition.unlink()
        exported = self.root / "exported"
        exported.mkdir()
        report = exported / "report.md"
        report.write_text(resolved, encoding="utf-8")
        rebuilt = reporter.build(report, exported / "report.html", {})
        self.assertEqual(attachment(rebuilt, "library_counts.csv"), expected)

    def test_include_base_dir_rejects_invalid_values_and_library_setting(self):
        for value in [None, 1, [], {}, ""]:
            with self.subTest(base_dir=value), self.assertRaisesRegex(ValueError, "base_dir"):
                reporter.parse_report("```report\n" + yaml.safe_dump(self.config | {"base_dir": value}) + "```\n")
        (self.root / "library.yml").write_text("base_dir: .\n", encoding="utf-8")
        self.config["include"] = ["library.yml"]
        self.write_report()
        with self.assertRaisesRegex(ValueError, "library definitions.*base_dir"):
            reporter.build(self.report, self.output, {})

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

    def test_vega_lite_chart_gets_query_data_and_theme(self):
        layered = {"layer": [{"mark": "bar", "encoding": {"x": {"field": "channel", "type": "ordinal"},
                                                          "y": {"field": "responses", "type": "quantitative"}}},
                             {"mark": {"type": "rule", "color": "#e5484d"},
                              "encoding": {"y": {"datum": 4}}}],
                   "title": "Responses with threshold",
                   "config": {"axis": {"labelFontSize": 13}}}
        self.config["charts"]["layered"] = {"query": "channels", "vega_lite": layered}
        self.write_report("{{ chart:errors }}\n\n{{ chart:layered }}\n")
        page = reporter.build(self.report, self.output, {})
        spec = embedded(page, "chart-specs")["layered"]
        datasets = embedded(page, "chart-data")
        self.assertEqual(spec["data"], {"name": "channels"})
        self.assertEqual(list(datasets), ["channels"])
        self.assertEqual(datasets["channels"]["columns"][0], "channel")
        self.assertEqual([row[0] for row in datasets["channels"]["values"]], [1, 2])
        self.assertEqual(spec["config"], {"axis": {"labelFontSize": 13}})
        self.assertEqual(spec["layer"], layered["layer"])
        columns, values = datasets["channels"]["columns"], datasets["channels"]["values"]
        rows = [dict(zip(columns, row, strict=True)) for row in values]
        light = reporter.chart_spec(self.config["charts"]["layered"], columns, rows)
        self.assertEqual(light["config"]["axis"]["labelFontSize"], 13)
        self.assertEqual(light["config"]["axis"]["gridColor"], "#f0f0f1")
        self.assertEqual(embedded(page, "chart-themes")["dark"]["background"], "#161618")

        for bad, message in [({"data": {"url": "x.csv"}, "mark": "bar"}, "cannot declare data"),
                             ({"layer": [{"data": {"url": "https://example.com/x.csv"}, "mark": "bar"}]},
                              "cannot declare data"),
                             ({"mark": "image", "encoding": {"url": {"field": "channel"}}}, "cannot use image marks"),
                             ({"layer": [{"mark": {"type": "image"}}]}, "cannot use image marks"),
                             ({"mark": "point", "encoding": {"url": {"value": "https://example.com/a.png"}}},
                              "cannot load URLs")]:
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, message):
                reporter.chart_spec({"query": "channels", "vega_lite": bad}, [], [])
        with self.assertRaisesRegex(ValueError, "remove x"):
            reporter.chart_spec({"query": "channels", "vega_lite": {"mark": "bar"}, "x": "channel"}, [], [])
        self.config["charts"]["layered"]["vega_lite"] = {"mark": "nonsense"}
        del self.config["charts"]["errors"]
        self.write_report("{{ chart:layered }}\n")
        with self.assertRaisesRegex(ValueError, "Chart layered: Vega-Lite to SVG conversion failed"):
            reporter.build(self.report, self.output, {})

    def test_static_and_interactive_charts_share_one_vega_lite_version(self):
        self.write_report()
        content = reporter.build(self.report, self.output, {}).read_text(encoding="utf-8")
        bundle = content
        self.assertRegex(bundle, r'"' + re.escape(reporter.VEGA_LITE) + r'\.\d+"')

    def test_large_charts_fall_back_to_png_and_text_downloads_are_percent_encoded(self):
        (self.root / "events.csv").write_text(
            "group_id,channel,responses,errors\n" + "".join(f"A,{i},{i % 7},1\n" for i in range(1, 5002)),
            encoding="utf-8")
        self.config["queries"]["channels"] = ("SELECT channel, responses, errors, "
                                              "'a \"quoted\" & <tagged> 100%' AS note "
                                              "FROM events WHERE group_id = $group_id ORDER BY channel")
        self.config["charts"]["errors"] = {"query": "channels", "type": "point", "x": "channel:Q", "y": "responses:Q"}
        self.write_report("{{ chart:errors }}\n")
        page = reporter.build(self.report, self.output, {})
        content = page.read_text(encoding="utf-8")
        self.assertIn('<img src="data:image/png;base64,', content)
        self.assertEqual(content.split('<div class="content">')[1].split("<footer>")[0].count("<svg"), 0)
        self.assertIn('href="data:text/csv;charset=utf-8,channel,responses', content)
        rows = list(csv.DictReader(io.StringIO(attachment(page, "channels.csv").decode())))
        self.assertEqual(len(rows), 5001)
        self.assertEqual(rows[0]["note"], 'a "quoted" & <tagged> 100%')

    def test_list_parameters_bind_as_lists(self):
        self.config["parameters"] = {"groups": ["A"]}
        self.config["queries"] = {"channels": "SELECT group_id, channel, responses FROM events "
                                              "WHERE group_id IN (SELECT unnest($groups)) ORDER BY ALL"}
        self.config["charts"] = {}
        self.write_report("{{ table:channels }}\n")

        def groups(overrides):
            page = reporter.build(self.report, self.output, overrides)
            return [row["group_id"] for row in csv.DictReader(io.StringIO(attachment(page, "channels.csv").decode()))]

        self.assertEqual(groups({}), ["A", "A"])
        self.assertEqual(groups({"groups": "A,B"}), ["A", "A", "B"])
        self.assertEqual(groups({"groups": "B"}), ["B"])
        self.assertEqual(groups({"groups": ["B", "A"]}), ["A", "A", "B"])
        self.assertEqual(groups({"groups": None}), [])
        provenance = json.loads(attachment(self.output, "provenance.json"))
        self.assertEqual(provenance["parameters"]["groups"], [])
        with self.assertRaisesRegex(ValueError, "mixes value types"):
            reporter.build(self.report, self.output, {"groups": ["A", 1]})
        with self.assertRaisesRegex(ValueError, "list of scalars"):
            reporter.build(self.report, self.output, {"groups": [["A"]]})
        self.assertEqual(reporter.parameter_value("ids", "1, 2", [0]), [1, 2])

    def test_text_overrides_take_the_declared_parameter_type(self):
        value = reporter.parameter_value
        self.assertEqual(value("series", "no", "alpha"), "no")
        self.assertEqual(value("series", "0012", "x"), "0012")
        self.assertIs(value("flag", "yes", False), True)
        self.assertIs(value("flag", "OFF", True), False)
        self.assertEqual(value("count", "5", 1), 5)
        self.assertEqual(value("ratio", "0.5", 1.0), 0.5)
        self.assertEqual(value("day", "2026-02-03", date(2026, 1, 1)), date(2026, 2, 3))
        self.assertEqual(value("at", "2026-02-03T04:05:00", datetime(2026, 1, 1)), datetime(2026, 2, 3, 4, 5))
        self.assertEqual(value("countries", "NO,GB", ["FR"]), ["NO", "GB"])
        self.assertEqual(value("days", "2026-01-01", [date(2026, 1, 2)]), [date(2026, 1, 1)])
        self.assertEqual(value("tags", "[a, b]", ["x"]), ["a", "b"])
        self.assertEqual(value("unknown", "3", None), 3)
        for args in [("count", "five", 1), ("flag", "maybe", True), ("day", "tomorrow", date(2026, 1, 1)),
                     ("ids", "1,x", [0])]:
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, "cannot read"):
                value(*args)
        self.write_report()
        cli = subprocess.run([sys.executable, "-m", "querymd", str(self.report), "--param", "group_id=no"],
                             capture_output=True, text=True, check=False)
        self.assertEqual(cli.returncode, 0, cli.stderr)
        self.assertEqual(json.loads(attachment(self.output, "provenance.json"))["parameters"]["group_id"], "no")

    def test_table_definitions_format_label_and_align_columns(self):
        self.config["tables"] = {
            "channel_table": {"query": "channels",
                              "columns": {"error_pct": {"format": ".1f", "label": "Error %"},
                                          "responses": ",d"}},
        }
        self.config["queries"]["ratios"] = "SELECT 0.1 + 0.2 AS ratio, 20.0 AS whole, 'x' AS label"
        self.write_report("{{ chart:errors }}\n\n{{ table:channel_table }}\n\n{{ table:ratios }}\n")
        content = reporter.build(self.report, self.output, {}).read_text(encoding="utf-8")
        self.assertIn("<th scope='col' class='num'>Error %</th>", content)
        self.assertIn("<td class='num'>20.0</td>", content)
        self.assertIn("<td class='num'>0.3</td>", content)
        self.assertIn("<td>x</td>", content)
        self.assertNotIn("0.30000000000000004", content.split("<footer>")[0])
        rows = list(csv.DictReader(io.StringIO(attachment(self.output, "channels.csv").decode())))
        self.assertEqual(rows[0]["error_pct"], "20.0")

        self.config["tables"]["channel_table"]["columns"] = {"missing": ".1f"}
        self.config["charts"] = {}
        self.write_report("{{ table:channel_table }}\n")
        with self.assertRaisesRegex(ValueError, "unknown columns missing"):
            reporter.build(self.report, self.output, {})
        self.config["tables"]["channel_table"]["columns"] = {"error_pct": ",d"}
        self.write_report("{{ table:channel_table }}\n")
        with self.assertRaisesRegex(ValueError, "cannot apply"):
            reporter.build(self.report, self.output, {})
        self.config["tables"] = {"channels": {"limit": 1}}
        self.write_report("{{ table:channels }}\n")
        content = reporter.build(self.report, self.output, {}).read_text(encoding="utf-8")
        self.assertEqual(content.split("</table>")[0].count("<tr>"), 2)
        self.assertIn("Showing the first 1 of 2 rows", content)
        self.assertEqual(len(list(csv.DictReader(io.StringIO(attachment(self.output, "channels.csv").decode())))), 2)
        for bad in [0, -3, 1.5, True, "10"]:
            self.config["tables"] = {"channels": {"limit": bad}}
            self.write_report("{{ table:channels }}\n")
            with self.subTest(limit=bad), self.assertRaisesRegex(ValueError, r"tables.channels.limit: "):
                reporter.build(self.report, self.output, {})
        self.config["tables"] = {"ratios": {"query": "channels"}}
        self.write_report("{{ table:ratios }}\n")
        with self.assertRaisesRegex(ValueError, "shares its name"):
            reporter.build(self.report, self.output, {})

    def test_unused_definitions_warn_and_are_not_rendered(self):
        library = self.root / "charts.yml"
        library.write_text(yaml.safe_dump({"charts": {"library_only": {"query": "channels", "x": "channel",
                                                                       "y": "responses"}}}), encoding="utf-8")
        self.config["include"] = ["charts.yml"]
        self.config["charts"]["forgotten"] = {"query": "channels", "x": "channel", "y": "errors"}
        self.config["parameters"]["unused"] = 1
        self.write_report()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            page = reporter.build(self.report, self.output, {})
        messages = sorted(str(item.message) for item in caught
                          if issubclass(item.category, reporter.UnusedDefinitionWarning))
        self.assertEqual(len(messages), 2)
        self.assertIn("Chart forgotten", messages[0])
        self.assertIn("Parameter unused", messages[1])
        content = page.read_text(encoding="utf-8")
        self.assertIn('data-chart="errors"', content)
        self.assertNotIn('data-chart="forgotten"', content)
        self.assertNotIn('data-chart="library_only"', content)

        previous = page.read_bytes()
        with warnings.catch_warnings():
            warnings.simplefilter("error", reporter.UnusedDefinitionWarning)
            with self.assertRaises(reporter.UnusedDefinitionWarning):
                reporter.build(self.report, self.output, {})
        self.assertEqual(previous, page.read_bytes())
        strict = subprocess.run([sys.executable, "-m", "querymd", str(self.report), "--strict"],
                                capture_output=True, text=True)
        self.assertEqual(strict.returncode, 1)
        self.assertIn("Chart forgotten", strict.stderr)

    def test_watch_tracks_inputs_and_rebuilds(self):
        library = self.root / "library.yml"
        evidence = self.root / "extract.txt"
        evidence.write_text("v1\n", encoding="utf-8")
        library.write_text(yaml.safe_dump({"queries": {"extra": "SELECT 1 AS one"}, "evidence": ["extract.txt"]}),
                           encoding="utf-8")
        self.config["include"] = ["library.yml"]
        self.write_report()
        self.assertEqual(reporter.watched_files(self.report, set()),
                         {self.report, library, self.root / "events.csv", evidence})
        self.report.write_text("no report block", encoding="utf-8")
        self.assertEqual(reporter.watched_files(self.report, {library}), {self.report, library})
        self.write_report()

        process = subprocess.Popen([sys.executable, "-m", "querymd", str(self.report), "--watch"],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(process.wait)
        self.addCleanup(process.stderr.close)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.kill)
        lines = queue.Queue()
        for stream in (process.stdout, process.stderr):
            threading.Thread(target=lambda stream=stream: [lines.put(line) for line in stream], daemon=True).start()

        seen = []

        def wait_for(text: str, occurrence: int) -> None:
            # stdout and stderr arrive on separate threads, so lines can interleave in any order; count
            # matches instead of discarding lines. A missed rebuild fails rather than hanging the suite.
            deadline = time.monotonic() + 60
            while sum(text in line for line in seen) < occurrence:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.fail(f"Watcher printed {text!r} fewer than {occurrence} times in 60 seconds: {seen}")
                try:
                    seen.append(lines.get(timeout=remaining))
                except queue.Empty:
                    pass

        wait_for(str(self.output), 1)
        # Edit only once the watcher has taken its snapshot, or the change could go unseen.
        wait_for("Watching", 1)
        first = attachment(self.output, "channels.csv")
        with (self.root / "events.csv").open("a", encoding="utf-8") as handle:
            handle.write("A,3,7,0\n")
        wait_for(str(self.output), 2)
        self.assertNotEqual(first, attachment(self.output, "channels.csv"))
        wait_for("Watching", 2)
        self.config["queries"]["channels"] = "SELECT broken FROM"
        self.write_report()
        wait_for("Report failed", 1)
        wait_for("Watching", 3)
        self.assertIsNone(process.poll())

    def test_schema_names_every_typo_with_its_location(self):
        self.config["tables"] = {"channels": {"colums": {"errors": ",d"}}}
        self.config["charts"]["errors"]["titel"] = "Typo"
        self.write_report()
        with self.assertRaises(ValueError) as caught:
            reporter.build(self.report, self.output, {})
        message = str(caught.exception)
        self.assertIn("The report block does not match the report schema", message)
        self.assertIn("charts.errors: Additional properties are not allowed ('titel' was unexpected)", message)
        self.assertIn("tables.channels: Additional properties are not allowed ('colums' was unexpected)", message)
        library = self.root / "library.yml"
        library.write_text("charts:\n  extra: {query: channels, type: area, x: channel, y: errors}\n", encoding="utf-8")
        self.config = {"include": ["library.yml"]}
        self.report.write_text("```report\ninclude: [library.yml]\n```\n", encoding="utf-8")
        expected = re.escape(str(library)) + r"(?s:.*)charts.extra.type: 'area' is not one of"
        with self.assertRaisesRegex(ValueError, expected):
            reporter.build(self.report, self.output, {})
        printed = subprocess.run([sys.executable, "-m", "querymd", "schema"],
                                 capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(printed.stdout)["title"], "querymd report or library definition")

    def test_check_validates_everything_without_writing(self):
        self.write_report()
        command = [sys.executable, "-m", "querymd", "check", str(self.report)]
        ok = subprocess.run(command, capture_output=True, text=True, check=False)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("OK: 1 queries (2 rows), 1 charts, 0 tables, 2 references", ok.stdout)
        self.assertFalse(self.output.exists())

        library = self.root / "library.yml"
        library.write_text(yaml.safe_dump({"charts": {"unused_broken": {"query": "channels", "x": "channel",
                                                                        "y": "missing_column"}}}), encoding="utf-8")
        self.config["include"] = ["library.yml"]
        self.write_report()
        reporter.build(self.report, self.output, {})
        failed = subprocess.run(command, capture_output=True, text=True, check=False)
        self.assertEqual(failed.returncode, 1)
        self.assertIn("Check failed: Chart unused_broken: Invalid chart field: missing_column", failed.stderr)

        library.write_text("{}\n", encoding="utf-8")
        self.config["parameters"]["unused"] = 1
        self.write_report()
        warned = subprocess.run(command, capture_output=True, text=True, check=False)
        self.assertEqual(warned.returncode, 0)
        self.assertIn("Warning: Parameter unused", warned.stderr)
        strict = subprocess.run([*command, "--strict"], capture_output=True, text=True, check=False)
        self.assertEqual(strict.returncode, 1)
        with_param = subprocess.run([*command, "--param", "group_id=B"], capture_output=True, text=True, check=False)
        self.assertIn("(1 rows)", with_param.stdout)

if __name__ == "__main__":
    unittest.main()
