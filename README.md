# QueryMD

Build a report from Markdown, SQL queries, and reusable chart definitions.
The output is one standalone HTML file with interactive charts, fonts, styles, data
downloads, and provenance embedded. It needs no network connection or supporting files.

## Run the example

From this folder:

```bash
uv run querymd examples/measurements/report.md
```

For a fuller report (a headline that states the finding, a KPI strip, cards, a highlighted
chart, a table with bars and an at-risk callout, all on invented batch data):

```bash
uv run querymd examples/batch-review/report.md
```

Open `examples/measurements/report.html`. The example uses invented measurements.
It uses only the included CSV and query library.

To select other series:

```bash
uv run querymd examples/measurements/report.md --param series=alpha,beta
```

To rebuild whenever the report, its library files, sources, or evidence change:

```bash
uv run querymd examples/measurements/report.md --watch
```

A failed rebuild prints the error, keeps the previous report, and keeps watching.
Add `--strict` to fail on charts, tables, or parameters the report defines but never uses.

To print a PDF alongside the HTML, for a document-management system or a batch record:

```bash
uv run querymd examples/measurements/report.md --pdf
```

The PDF goes next to the HTML unless you give a path (`--pdf out/review.pdf`). It uses the
report's print layout, with a footer giving the title, snapshot hash and page numbers on every
page. Paper is A4 unless you pass `--paper letter`. Printing needs Chrome, Chromium or Edge on
Linux or macOS; querymd finds a common install, or set `QUERYMD_BROWSER` to the browser's path.
No other dependency is needed. As with the HTML, querymd replaces only PDFs a browser printed,
and `--watch` reprints after each rebuild.

To validate a report without writing anything, for example in CI:

```bash
uv run querymd check examples/measurements/report.md
```

`check` loads the sources, runs every query, and compiles every chart and table, including
library charts the report does not reference. It exits non-zero on the first problem.

Report blocks and library files are checked against a JSON Schema, which catches misspelt
settings. `querymd schema` prints it. For autocomplete in editors that use the YAML language
server, start a library file with:

```yaml
# yaml-language-server: $schema=https://raw.githubusercontent.com/phlohouse/querymd/main/src/querymd/report.schema.json
```

## Use your own data

Create a Markdown report with a top fenced `report` YAML block. Declare CSV, Parquet, JSON,
read-only DuckDB, or Iceberg sources in that report (Iceberg needs `uv sync --extra iceberg`). Include reusable query and chart definitions from any directory.
Library files describe queries and charts against named sources; reports supply the data paths.

For an existing report outside this folder:

```bash
uv run --project /path/to/querymd querymd /path/to/your/report.md
```

The HTML file goes beside the Markdown. Use `-o` or `--output /path/to/output.html` to change it.
Paths inside reports resolve relative to the report file, regardless of the working directory.
The **Resolved definition** download includes imported definitions with overrides applied.

The [report format reference](docs/report-format.md) describes sources, parameters, charts,
composition, and overrides. Python callers use `querymd.render.build(report, output, overrides)`.

## Run the queries somewhere else

QueryMD loads a report's `sources` into DuckDB and runs the SQL there. A Python program can run
the SQL itself instead, for example on a warehouse, and hand the rows to QueryMD. Such a report
has no `sources`; its SQL names tables that already exist.

```python
from pathlib import Path

import querymd


class Warehouse:
    def run(self, name, sql, parameters):
        cursor = connection.execute(sql, parameters)
        columns = [column[0] for column in cursor.description]
        return querymd.Answer(columns, cursor.fetchall(), parameters=set(parameters))

    def sources(self):
        return {"warehouse": {"host": "db.example.com"}}  # recorded in the report's provenance


page = querymd.compose(Path("weekly.md"), {"week": 7}, runner=Warehouse())
```

`compose` returns the HTML page and writes no file. Pass `text` to render a draft that isn't saved
yet, and `root` to refuse `include` and `evidence` files outside a directory. `querymd.resolve`
checks a report without running it, and returns its title, queries and parameters.

To match the app that shows the page, pass `fonts`. The page embeds the WOFF2 files, and the static
charts read the TTF, so `family` must be the name that the TTF itself declares:

```python
fonts = querymd.Fonts(
    text=querymd.Typeface("Geist", Path("Geist-Variable.woff2"), Path("Geist-Variable.ttf")),
    code=querymd.Typeface("Geist Mono", Path("GeistMono-Variable.woff2")),
)
page = querymd.compose(Path("weekly.md"), runner=Warehouse(), fonts=fonts)
```

## Reference from another project

QueryMD is published on PyPI as `phlo-querymd`. The import name and the command are still `querymd`:

```bash
uv add phlo-querymd
uv run querymd path/to/report.md
```

To work against a local checkout instead, point uv at it:

```toml
[project]
dependencies = ["phlo-querymd"]

[tool.uv.sources]
phlo-querymd = { path = "../querymd", editable = true }
```

The package contains the renderer and its assets. It contains no project data or query libraries.

## Validate locally

```bash
uv run ruff check src tests
uv run python -m unittest discover -s tests -v
uv build --out-dir /tmp/querymd-dist
```

Or use `make install`, `make test`, `make lint` and `make build`.

Dependencies are declared in `pyproject.toml`. After installation, `uv run --offline`
prevents package downloads. The default appearance uses locally bundled Inter Variable
and OpenMono fonts (licenses in `src/querymd/assets/fonts`). Vega renders the charts with an
Interfere-inspired categorical palette. The same series colours appear in light and dark modes;
backgrounds, labels, and grid lines follow the system colour scheme, including live changes.
PNG and SVG downloads are drawn in the browser and match the displayed theme.
Each query's rows are stored once, however many charts use them. A light static SVG of each
chart is the fallback without JavaScript and the version used for printing.

## Releasing

Versions come from git tags. To release, put the new version in `RELEASE` and merge that change
to `main`:

```bash
make release-check VERSION=0.2.0   # optional: build locally at that version without tagging
echo 0.2.0 > RELEASE               # then open a PR and merge it
```

The release workflow tags the merge commit `v0.2.0` (it refuses a version that is not newer than
the latest tag, and does nothing if the tag exists) and starts the publish workflow on that tag.
Publishing reruns CI, builds the sdist and wheel, uploads them to PyPI as `phlo-querymd` through
trusted publishing (the `pypi` environment), and creates a GitHub release with the built files
attached. `make release VERSION=0.2.0` still tags and pushes from a local clone, which runs the
same publish workflow.
