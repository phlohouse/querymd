"""Report header (eyebrow, tags, lead) and text components (callouts, card grids, chips)."""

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


def content(page: Path) -> str:
    return page.read_text(encoding="utf-8").split('<div class="content">')[1].split("<footer>")[0]


class ComponentTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.report = self.root / "report.md"
        self.output = self.root / "report.html"
        (self.root / "runs.csv").write_text("batch,yield\nB001,0.81\nB002,0.77\n", encoding="utf-8")
        self.config = {
            "title": "Yield review",
            "parameters": {"week": "2026-11-02"},
            "sources": {"runs": {"type": "csv", "path": "runs.csv"}},
            "queries": {"summary": "SELECT count(*) AS batches, avg(yield) AS mean_yield FROM runs",
                        "runs": "SELECT batch, yield FROM runs ORDER BY batch"},
        }

    def build(self, body: str) -> str:
        self.report.write_text("```report\n" + yaml.safe_dump(self.config) + "```\n\n" + body, encoding="utf-8")
        return content(reporter.build(self.report, self.output, {}))

    def test_header_has_eyebrow_tags_and_lead(self):
        self.config |= {"eyebrow": "Weekly report · {{ param:week }}",
                        "tags": [{"text": "Stable", "status": "good"}, "{{ value:summary.batches }} batches",
                                 {"text": "<b>raw</b>"}]}
        html = self.build("Before the title.\n\n# Yields held.\n\nThe lead paragraph.\n\nA normal paragraph.\n")
        self.assertIn('<p class="eyebrow">Weekly report · 2026-11-02</p>\n<h1>Yields held.</h1>', html)
        self.assertIn('<p class="tags"><span class="chip good">Stable</span><span class="chip">2 batches</span>'
                      '<span class="chip">&lt;b&gt;raw&lt;/b&gt;</span></p>', html)
        self.assertIn('<p class="lead">The lead paragraph.</p>\n<p>A normal paragraph.</p>', html)
        self.assertIn("<p>Before the title.</p>", html)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            html = self.build("No title here.\n")
        self.assertTrue(html.startswith('<p class="eyebrow">'))
        self.assertNotIn('class="lead"', html)
        # A parameter used only in the eyebrow counts as used.
        self.assertFalse([item for item in caught if issubclass(item.category, reporter.UnusedDefinitionWarning)])

        self.config["tags"] = [{"text": "Odd", "status": "purple"}]
        with self.assertRaisesRegex(ValueError, "tags.0"):
            self.build("# Title\n")
        self.config["tags"] = ["{{ value:summary.missing }}"]
        with self.assertRaisesRegex(ValueError, "query summary has no column missing"):
            self.build("# Title\n")

    def test_callouts_cards_and_chips(self):
        html = self.build(
            "::: callout warn At risk: {{ value:summary.batches }} batches\n"
            "**Two batches fell below target**\n\nCheck the feed lot.\n\n{{ table:runs }}\n:::\n\n"
            "::: callout\nPlain note.\n:::\n\n"
            "::: callout good\nNo title.\n:::\n\n"
            ":::: cards\n::: card\n#### First\n\nBody text.\n\n[Escalations 19 → 12]{.chip}\n:::\n"
            "::: card\n#### Second\n\n[Below target]{.chip .warn} and [+4 pts]{.good}\n:::\n::::\n")
        self.assertRegex(html, r'<aside class="callout warn"><p class="callout-title"><svg[^>]*>.*?</svg>'
                               r'<span>At risk: 2 batches</span></p>')
        self.assertIn("<strong>Two batches fell below target</strong>", html)
        self.assertRegex(html, r'(?s)<aside class="callout warn">.*<table>.*</aside>')
        self.assertIn('<aside class="callout info">\n<p>Plain note.</p>', html)
        self.assertIn('<aside class="callout good">\n<p>No title.</p>', html)
        self.assertRegex(html, r'(?s)<div class="cards">\s*<div class="card">\s*<h4>First</h4>')
        self.assertIn('<span class="chip">Escalations 19 → 12</span>', html)
        self.assertIn('<span class="chip warn">Below target</span> and <span class="good">+4 pts</span>', html)

    def test_spans_allow_only_documented_styles(self):
        for body, message in [("[x]{.god}", r"Unknown span style \.god"),
                              ("[x]{onclick=steal}", "Unknown span style {}"),
                              ("[x]{#anchor}", "Unknown span style {}")]:
            with self.subTest(body=body), self.assertRaisesRegex(ValueError, message):
                self.build(body + "\n")
        html = self.build("Literal `[x]{.god}` in code, and a [link](https://example.com).\n\n"
                          "[x]{onclick=alert(1)}\n")
        self.assertIn("<p>[x]{onclick=alert(1)}</p>", html)
        self.assertNotIn("onclick=", html.replace("{onclick=alert(1)}", ""))
        self.assertIn("<code>[x]{.god}</code>", html)
        self.assertNotRegex(html, re.escape('href="https://example.com"') + r"[^>]*class=")


    def test_stats_strip_shows_values_deltas_and_trends(self):
        self.config["queries"] |= {
            "change": "SELECT 131 AS users, 9 AS users_change, 0.73 AS answered, 4.0 AS answered_pts, "
                      "12 AS escalations, -7 AS escalation_change, 5 AS flat, 0 AS flat_change",
            "weekly": "SELECT * FROM (VALUES (1, 90), (2, 110), (3, 131)) AS t(week, users)",
        }
        self.config["stats"] = {"headline": [
            {"label": "Active users", "value": "change.users", "format": ",d", "delta": "change.users_change",
             "compare": "vs. last week", "trend": "weekly.users"},
            {"label": "Answered", "value": "change.answered", "format": ".0%", "delta": "change.answered_pts",
             "delta_format": "{:.0f} pts", "compare": "vs. {{ param:week }}"},
            {"label": "Escalations", "value": "change.escalations", "delta": "change.escalation_change",
             "better": "lower"},
            {"label": "Batches", "value": "change.flat", "delta": "change.flat_change", "better": "neither"},
        ]}
        html = self.build("# Title\n\n{{ stats:headline }}\n")
        self.assertIn('<div class="stats"><div class="stat"><div class="stat-label">Active users</div>', html)
        self.assertIn('<span>131</span><svg class="spark"', html)
        self.assertEqual(html.count('class="spark-now"'), 1)
        self.assertIn('<span class="delta good">↑ 9</span><span class="compare">vs. last week</span>', html)
        self.assertIn('<span>73%</span>', html)
        self.assertIn('<span class="delta good">↑ 4 pts</span><span class="compare">vs. 2026-11-02</span>', html)
        self.assertIn('<span class="delta good">↓ 7</span>', html)
        self.assertIn('<span class="delta">No change</span>', html)

        self.config["stats"]["headline"][3]["better"] = "sideways"
        with self.assertRaisesRegex(ValueError, "sideways"):
            self.build("{{ stats:headline }}\n")
        self.config["stats"] = {"headline": [{"label": "Users", "value": "weekly.users"}]}
        with self.assertRaisesRegex(ValueError, "query weekly returns 3 rows"):
            self.build("{{ stats:headline }}\n")
        with self.assertRaisesRegex(ValueError, "Unknown stats reference: other"):
            self.build("{{ stats:other }}\n")
        self.config["stats"] = {"headline": [{"label": "Users", "value": "change.users", "format": "{:.1f} pts"}]}
        self.assertIn("<span>131.0 pts</span>", self.build("{{ stats:headline }}\n"))
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            self.build("# Nothing referenced\n")
        self.assertTrue(any("Stats headline is defined in the report but never referenced" in str(item.message)
                            for item in caught))

    def test_table_columns_draw_bars_thresholds_and_deltas(self):
        self.config["queries"]["teams"] = (
            "SELECT * FROM (VALUES ('Finance', 0.92, 3.5, 18), ('Legal', 0.43, -2.0, 6), ('Ops', 0.5, 0.0, 9)) "
            "AS t(team, utilization, change, seats)")
        self.config["tables"] = {"teams": {"columns": {
            "utilization": {"format": ".0%", "bar": 1, "warn_below": 0.5},
            "change": {"format": "{:+.1f} pts", "delta": "higher"},
            "seats": {"bar": True, "warn_above": 10},
        }}}
        html = self.build("{{ table:teams }}\n")
        self.assertIn("<td class='num bar-cell'><span class=\"cell-bar\"><span style=\"width:92.0%\"></span></span>"
                      "<span class=\"cell-value\">92%</span></td>", html)
        self.assertIn("<td class='num warn-cell bar-cell'><span class=\"cell-bar\"><span style=\"width:43.0%\">", html)
        self.assertIn("<span class=\"delta good\">+3.5 pts</span>", html)
        self.assertIn("<span class=\"delta bad\">\u22122.0 pts</span>", html)
        self.assertIn("<span class=\"delta\">+0.0 pts</span>", html)
        self.assertIn("<td class='num warn-cell bar-cell'><span class=\"cell-bar\"><span style=\"width:100.0%\">", html)
        self.assertIn("<span style=\"width:33.3%\"></span></span><span class=\"cell-value\">6</span>", html)
        for column, message in [({"bar": -1}, "does not match the report schema"),
                                ({"delta": "up"}, "does not match the report schema"),
                                ({"warn_below": "low"}, "does not match the report schema")]:
            self.config["tables"]["teams"]["columns"]["seats"] = column
            with self.subTest(column=column), self.assertRaisesRegex(ValueError, message):
                self.build("{{ table:teams }}\n")
        with self.assertRaisesRegex(ValueError, "bar must be true or a positive maximum"):
            reporter.table_settings("teams", {"teams": {"columns": {"seats": {"bar": 0}}}}, {"teams": "SELECT 1"})

    def test_charts_take_date_labels_highlight_value_labels_and_headline(self):
        rows = [{"week": "2026-10-26", "users": 90}, {"week": "2026-11-02", "users": 131}]
        settings = {"query": "q", "type": "bar", "x": "week:O", "y": "users", "x_format": "%-d %b",
                    "highlight": "last", "labels": True, "headline": {"label": "This week", "value": "s.users"}}
        spec = reporter.chart_spec(settings, ["week", "users"], rows)
        self.assertEqual(spec["layer"][0]["encoding"]["x"]["axis"]["labelExpr"],
                         'utcFormat(toDate(datum.value), "%-d %b")')
        self.assertEqual(spec["layer"][0]["transform"][0]["calculate"],
                         'datum["week"] === "2026-11-02" ? \'current\' : \'other\'')
        self.assertEqual(spec["layer"][0]["encoding"]["color"]["scale"]["range"], "highlight")
        self.assertEqual(spec["layer"][1]["encoding"]["color"]["scale"]["range"], "highlight_text")
        self.assertEqual(spec["resolve"], {"scale": {"color": "independent"}})
        self.assertNotIn("title", spec)
        self.assertEqual(spec["config"]["range"]["highlight"][1], reporter.PALETTE[0])
        with self.assertRaisesRegex(ValueError, "cannot be combined with series"):
            reporter.chart_spec(settings | {"series": "week"}, ["week", "users"], rows)

        self.config["queries"] |= {"weekly": "SELECT * FROM (VALUES ('2026-10-26', 90), ('2026-11-02', 131)) "
                                             "AS t(week, users)",
                                   "latest": "SELECT 131 AS users, 41 AS change"}
        self.config["charts"] = {"users": {"query": "weekly", "type": "bar", "x": "week", "y": "users",
                                           "highlight": "last", "labels": True,
                                           "headline": {"label": "This week", "value": "latest.users",
                                                        "delta": "latest.change", "format": ",d",
                                                        "compare": "since 26 Oct"}}}
        html = self.build("{{ chart:users }}\n")
        self.assertIn('<figure><div class="chart-headline"><div class="stat-label">This week</div>'
                      '<div class="headline-row"><span class="headline-value">131</span><div class="headline-delta">'
                      '<span class="delta good">↑ 41</span><span class="compare">since 26 Oct</span></div>', html)

if __name__ == "__main__":
    unittest.main()
