"""Source types beyond a single CSV: Parquet, JSON, glob patterns and Iceberg tables."""

import base64
import html
import importlib.util
import json
from pathlib import Path
import re
import tempfile
import unittest
import urllib.parse


if any(importlib.util.find_spec(name) is None for name in ["querymd", "duckdb", "yaml"]):
    raise unittest.SkipTest("Report dependencies are optional; run uv sync first")

import duckdb
import yaml

import querymd.render as reporter


ICEBERG = all(importlib.util.find_spec(name) is not None
              for name in ["pyiceberg", "pyarrow", "duckdb_extension_iceberg", "duckdb_extension_avro"])


def attachment(page: Path, name: str) -> bytes:
    match = re.search(r'href="data:[^",]*?(;base64)?,([^"]*)" download="' + re.escape(name) + '"',
                      page.read_text(encoding="utf-8"))
    if not match:
        raise AssertionError(f"Missing embedded download: {name}")
    if match[1]:
        return base64.b64decode(match[2])
    return urllib.parse.unquote_to_bytes(html.unescape(match[2]))


class SourceTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.report = self.root / "report.md"
        self.output = self.root / "report.html"

    def build(self, sources: dict, sql: str) -> tuple[list, dict]:
        config = {"sources": sources, "queries": {"rows": sql}}
        self.report.write_text("```report\n" + yaml.safe_dump(config) + "```\n\n{{ table:rows }}\n",
                               encoding="utf-8")
        page = reporter.build(self.report, self.output, {})
        rows = attachment(page, "rows.csv").decode().splitlines()
        provenance = json.loads(attachment(page, "provenance.json"))
        return rows, provenance["sources"]

    def test_parquet_json_and_glob_patterns(self):
        data = self.root / "data"
        (data / "2026").mkdir(parents=True)
        with duckdb.connect() as connection:
            connection.execute(f"COPY (SELECT 1 AS batch, 0.8 AS yield) TO '{data}/2026/a.parquet'")
            connection.execute(f"COPY (SELECT 2 AS batch, 0.7 AS yield) TO '{data}/2026/b.parquet'")
        (data / "runs.jsonl").write_text('{"batch": 3, "operator": "AB"}\n{"batch": 4, "operator": "CD"}\n',
                                         encoding="utf-8")
        (data / "extra.json").write_text('[{"batch": 5, "operator": "EF"}]', encoding="utf-8")
        (data / "q1.csv").write_text("batch,site\n6,Oxford\n", encoding="utf-8")
        (data / "q2.csv").write_text("batch,site\n7,Harwell\n", encoding="utf-8")

        rows, sources = self.build({"yields": {"type": "parquet", "path": "data/**/*.parquet"}},
                                   "SELECT batch, yield FROM yields ORDER BY batch")
        self.assertEqual(rows, ["batch,yield", "1,0.8", "2,0.7"])
        record = sources["yields"]
        self.assertEqual(record["pattern"], str(self.root.resolve() / "data/**/*.parquet"))
        self.assertEqual([Path(item["path"]).name for item in record["files"]], ["a.parquet", "b.parquet"])
        self.assertTrue(all(len(item["sha256"]) == 64 for item in record["files"]))

        rows, sources = self.build({"single": {"type": "parquet", "path": "data/2026/a.parquet"}},
                                   "SELECT batch FROM single")
        self.assertEqual(rows, ["batch", "1"])
        self.assertEqual(Path(sources["single"]["path"]).name, "a.parquet")
        self.assertIn("sha256", sources["single"])

        rows, _ = self.build({"runs": {"type": "json", "path": "data/*.json*"}},
                             "SELECT batch, operator FROM runs ORDER BY batch")
        self.assertEqual(rows, ["batch,operator", "3,AB", "4,CD", "5,EF"])

        rows, _ = self.build({"sites": {"type": "csv", "path": "data/q*.csv"}},
                             "SELECT batch, site FROM sites ORDER BY batch")
        self.assertEqual(rows, ["batch,site", "6,Oxford", "7,Harwell"])

        with self.assertRaisesRegex(ValueError, r"No files match .*/data/none/\*\.parquet"):
            self.build({"none": {"type": "parquet", "path": "data/none/*.parquet"}}, "SELECT 1")
        with self.assertRaisesRegex(ValueError, "does not match the report schema"):
            self.build({"bad": {"type": "xlsx", "path": "data/q1.csv"}}, "SELECT 1")

        self.report.write_text("```report\n" + yaml.safe_dump({
            "sources": {"yields": {"type": "parquet", "path": "data/**/*.parquet"},
                        "later": {"type": "csv", "path": "incoming/*.csv"}},
            "queries": {"rows": "SELECT 1 AS one"}}) + "```\n", encoding="utf-8")
        watched = reporter.watched_files(self.report, set())
        self.assertIn((data / "2026" / "b.parquet").resolve(), watched)
        self.assertIn((self.root / "incoming/*.csv").resolve(), watched)

    @unittest.skipUnless(ICEBERG, "Iceberg tests need the iceberg extra and the dev dependencies")
    def test_iceberg_tables_pin_a_snapshot(self):
        import pyarrow as pa
        from pyiceberg.catalog.sql import SqlCatalog

        catalog = SqlCatalog("lab", uri=f"sqlite:///{self.root}/catalog.db", warehouse=self.root.as_uri())
        # pyiceberg keeps a SQLite connection open; close it so ResourceWarning checks stay clean.
        self.addCleanup(catalog.engine.dispose)
        catalog.create_namespace("lab")
        table = catalog.create_table("lab.runs", schema=pa.schema([("batch", pa.string()), ("yield", pa.float64())]))
        table.append(pa.table({"batch": ["B001", "B002"], "yield": [0.81, 0.77]}))
        first = Path(table.metadata_location.removeprefix("file://"))
        first_snapshot = table.current_snapshot().snapshot_id
        table.append(pa.table({"batch": ["B003"], "yield": [0.9]}))
        latest = Path(table.metadata_location.removeprefix("file://"))
        directory = latest.parent.parent

        sql = "SELECT batch, yield FROM runs ORDER BY batch"
        rows, sources = self.build({"runs": {"type": "iceberg", "path": str(first.relative_to(self.root))}}, sql)
        self.assertEqual(rows, ["batch,yield", "B001,0.81", "B002,0.77"])
        self.assertEqual(sources["runs"]["snapshot_id"], first_snapshot)
        self.assertEqual(sources["runs"]["path"], str(first))
        self.assertEqual(len(sources["runs"]["sha256"]), 64)

        with self.assertRaisesRegex(ValueError, "no metadata/version-hint.text"):
            self.build({"runs": {"type": "iceberg", "path": str(directory)}}, sql)
        (directory / "metadata" / "version-hint.text").write_text(latest.name, encoding="utf-8")
        rows, sources = self.build({"runs": {"type": "iceberg", "path": str(directory)}}, sql)
        self.assertEqual(rows[-1], "B003,0.9")
        self.assertEqual(sources["runs"]["snapshot_id"], table.current_snapshot().snapshot_id)
        self.assertIn((directory / "metadata" / "version-hint.text").resolve(),
                      reporter.watched_files(self.report, set()))


if __name__ == "__main__":
    unittest.main()
