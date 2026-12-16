"""PDF output through a headless Chrome, Chromium or Edge."""

import importlib.util
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest


if any(importlib.util.find_spec(name) is None for name in ["querymd", "duckdb", "yaml"]):
    raise unittest.SkipTest("Report dependencies are optional; run uv sync first")

import yaml

import querymd.render as reporter


try:
    BROWSER = reporter.find_browser()
except ValueError:
    BROWSER = None


def pdf_text(pdf: Path) -> str | None:
    """The PDF's text when poppler's pdftotext is installed."""
    if not shutil.which("pdftotext"):
        return None
    return subprocess.run(["pdftotext", "-layout", str(pdf), "-"], capture_output=True, text=True, check=True).stdout


@unittest.skipUnless(BROWSER and os.name == "posix", "PDF tests need Chrome, Chromium or Edge on Linux or macOS")
class PdfTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.report = self.root / "report.md"
        self.output = self.root / "report.html"
        (self.root / "runs.csv").write_text("batch,yield\nB001,0.81\nB002,0.77\n", encoding="utf-8")
        config = {
            "title": "Yield review",
            "sources": {"runs": {"type": "csv", "path": "runs.csv"}},
            "queries": {"runs": "SELECT batch, yield FROM runs ORDER BY batch",
                        "summary": "SELECT avg(yield) AS mean_yield FROM runs"},
            "charts": {"yields": {"query": "runs", "type": "bar", "x": "batch", "y": "yield"}},
        }
        self.report.write_text("```report\n" + yaml.safe_dump(config) + "```\n\n# Yield review\n\n"
                               "Mean yield {{ value:summary.mean_yield | .1% }}.\n\n{{ chart:yields }}\n\n"
                               "{{ table:runs }}\n", encoding="utf-8")

    def test_prints_the_report_with_its_snapshot_and_page_numbers(self):
        reporter.build(self.report, self.output, {})
        pdf = reporter.write_pdf(self.output, self.root / "report.pdf")
        data = pdf.read_bytes()
        self.assertTrue(data.startswith(b"%PDF"))
        self.assertIn(b"Skia/PDF", data)
        self.assertRegex(data, rb"/MediaBox \[0 0 595\.9\d* 841\.9\d*\]")
        page = self.output.read_text(encoding="utf-8")
        snapshot = re.search(r'<meta name="querymd-snapshot" content="([0-9a-f]{12})">', page)[1]
        text = pdf_text(pdf)
        if text is not None:
            self.assertIn("Mean yield 79.0%.", text)
            self.assertIn(f"Yield review · Snapshot {snapshot}", text)
            self.assertIn("Page 1 of 1", text)
            self.assertIn("B002", text)

        letter = reporter.write_pdf(self.output, self.root / "report.pdf", paper="letter")
        self.assertRegex(letter.read_bytes(), rb"/MediaBox \[0 0 612 792\]")

    def test_refuses_unsafe_destinations(self):
        reporter.build(self.report, self.output, {})
        mine = self.root / "mine.pdf"
        mine.write_bytes(b"%PDF-1.7\nsomeone's own document\n")
        with self.assertRaisesRegex(ValueError, "Refusing to replace a PDF not printed by this renderer"):
            reporter.write_pdf(self.output, mine)
        self.assertEqual(mine.read_bytes(), b"%PDF-1.7\nsomeone's own document\n")
        for bad in [self.root / "report.txt", self.output]:
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "must be a .pdf file"):
                reporter.write_pdf(self.output, bad)
        with self.assertRaisesRegex(ValueError, "Paper must be one of a4, letter"):
            reporter.write_pdf(self.output, self.root / "x.pdf", paper="a3")

    def test_command_line_writes_html_and_pdf(self):
        command = [sys.executable, "-m", "querymd", str(self.report), "--pdf"]
        result = subprocess.run(command, capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split(), [str(self.output), str(self.root / "report.pdf")])
        self.assertTrue((self.root / "report.pdf").read_bytes().startswith(b"%PDF"))

        broken = subprocess.run(command, capture_output=True, text=True, check=False,
                                env={**os.environ, "QUERYMD_BROWSER": str(self.root / "missing-browser")})
        self.assertEqual(broken.returncode, 1)
        self.assertIn("PDF failed: QUERYMD_BROWSER is set to", broken.stderr)
        self.assertEqual(broken.stdout.split(), [str(self.output)])


if __name__ == "__main__":
    unittest.main()
