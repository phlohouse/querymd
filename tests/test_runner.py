"""Reports whose queries run somewhere other than QueryMD's own DuckDB."""

import importlib.util
from pathlib import Path
import tempfile
import unittest


DEPENDENCIES = ["querymd", "duckdb", "altair", "vl_convert", "yaml", "markdown_it", "jsonschema"]
if any(importlib.util.find_spec(name) is None for name in DEPENDENCIES):
    raise unittest.SkipTest("Report dependencies are not installed; run through uv")

import json
import re
import urllib.parse

import yaml

import querymd
from querymd import render as reporter


class Rows:
    """Answers every query with the same rows and remembers what it was asked."""

    def __init__(self, columns, rows, parameters=()):
        self.answer = querymd.Answer(columns, rows, set(parameters))
        self.asked = []

    def run(self, name, sql, parameters):
        self.asked.append((name, sql, parameters))
        return self.answer

    def sources(self):
        return {"raw.events": {"loaded_at": "2026-01-02T03:04:05Z"}}


class RunnerTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.outside = Path(temporary.name).resolve()
        self.root = self.outside / "project"
        self.root.mkdir()
        self.report = self.root / "report.md"
        self.config = {"title": "Weekly", "parameters": {"week": 7},
                       "queries": {"totals": "SELECT site, total FROM raw.events WHERE week = $week"}}
        self.rows = Rows(["site", "total"], [("North", 41), ("South", 1)], ["week"])

    def text(self, body="{{ table:totals }}\n"):
        return "```report\n" + yaml.safe_dump(self.config) + "```\n\n# Weekly\n\n" + body

    def compose(self, body="{{ table:totals }}\n", **settings):
        return querymd.compose(self.report, runner=self.rows, text=self.text(body), root=self.root, **settings)

    def test_fonts_replace_the_default_faces(self):
        own = reporter.ASSETS / "fonts"
        text = querymd.Typeface("House Sans", own / "OpenMono-Regular.woff2", own / "InterVariable.ttf")
        self.config["charts"] = {"sites": {"query": "totals", "type": "bar", "x": "site", "y": "total"}}
        page = self.compose("{{ chart:sites }}\n", fonts=querymd.Fonts(text=text))
        self.assertNotIn("Inter Variable", page)
        self.assertIn('--body: "House Sans"', page)
        self.assertIn('--body-features: normal', page)
        self.assertIn('--mono: "OpenMono"', page)
        self.assertEqual(page.count('"font":"House Sans"'), 2)
        self.assertRegex(page, r'<svg[^§]*font-family="House Sans"')
        self.assertEqual(set(self.provenance(page)["fonts"]), {"House Sans", "OpenMono"})

    def test_the_text_font_needs_a_ttf(self):
        with self.assertRaisesRegex(ValueError, "needs a TTF"):
            querymd.Fonts(text=querymd.Typeface("House Sans", Path("sans.woff2")))

    def provenance(self, page):
        links = re.findall(r'href="data:application/json[^,]*,([^"]+)"', page)
        return next(record for record in (json.loads(urllib.parse.unquote(link)) for link in links)
                    if "snapshot" in record)

    def test_a_draft_renders_from_the_runners_rows_without_a_file(self):
        page = self.compose(overrides={"week": 8})
        self.assertIn("North", page)
        self.assertEqual(self.rows.asked, [("totals", self.config["queries"]["totals"], {"week": 8})])
        self.assertEqual(self.provenance(page)["sources"], self.rows.sources())
        self.assertFalse(self.report.exists())

    def test_a_saved_report_is_read_from_its_file(self):
        self.report.write_text(self.text(), encoding="utf-8")
        self.assertIn("South", querymd.compose(self.report, runner=self.rows))

    def test_sources_are_refused_beside_a_runner_and_needed_without_one(self):
        with self.assertRaisesRegex(ValueError, "sources must not be empty"):
            querymd.compose(self.report, text=self.text())
        self.config["sources"] = {"events": {"type": "csv", "path": "events.csv"}}
        with self.assertRaisesRegex(ValueError, "remove sources"):
            self.compose()
        self.assertEqual(self.rows.asked, [])

    def test_runner_results_meet_the_same_limits(self):
        self.rows = Rows(["site", "site"], [("North", "South")])
        with self.assertRaisesRegex(ValueError, "Query totals: .*unique names"):
            self.compose()
        self.rows = Rows(["site"], [("North",)] * (reporter.MAX_ROWS + 1))
        with self.assertRaisesRegex(ValueError, "Query totals: .*100,000 rows"):
            self.compose()

    def test_a_parameter_the_runner_did_not_use_is_reported(self):
        self.rows = Rows(["site", "total"], [("North", 41)])
        with self.assertWarnsRegex(reporter.UnusedDefinitionWarning, "Parameter week"):
            self.compose()

    def test_files_outside_the_root_are_refused_unread(self):
        secret = self.outside / "secret.yaml"
        secret.write_text("password: hunter2\n", encoding="utf-8")
        (self.root / "link.yaml").symlink_to(secret)
        for key in ("include", "evidence"):
            for path in ("../secret.yaml", "link.yaml", str(secret), "../missing.yaml"):
                with self.subTest(key=key, path=path):
                    self.config.pop("include", None)
                    self.config.pop("evidence", None)
                    self.config[key] = [path]
                    with self.assertRaisesRegex(ValueError, "outside project") as caught:
                        self.compose()
                    self.assertNotIn("hunter2", str(caught.exception))

    def test_provenance_names_files_relative_to_the_root(self):
        (self.root / "shared.yaml").write_text("parameters: {week: 3}\n", encoding="utf-8")
        (self.root / "notes.txt").write_text("checked\n", encoding="utf-8")
        self.config |= {"include": ["shared.yaml"], "evidence": ["notes.txt"]}
        page = self.compose()
        record = self.provenance(page)
        self.assertEqual(record["definitions"][0]["path"], "shared.yaml")
        self.assertEqual(record["evidence"][0]["path"], "notes.txt")
        self.assertFalse(str(self.outside) in urllib.parse.unquote(page), "the page names the server's folders")


if __name__ == "__main__":
    unittest.main()
