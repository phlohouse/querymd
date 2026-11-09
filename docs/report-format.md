# Report format

Only parameters declared in the definition can be overridden. Values bind to `$name` SQL
parameters. They are never interpolated into SQL text.

Each report starts with a fenced `report` YAML block containing `title`, `parameters`,
and an `include` list of library files, local `sources`, `queries`, or `charts`, or both.
Include paths are relative to the Markdown file by default. Set `base_dir` to share a directory
across the include list. Relative `base_dir` paths resolve from the Markdown file's directory.
Absolute paths also work. For example:

```yaml
base_dir: ../queries/robot-channels
include:
- error-types.yml
- monthly-error-rate.yml
- monthly-activity.yml
```

`base_dir` affects only includes and is a report-only setting. Each library file resolves its
source and evidence paths relative to itself. Local source and evidence paths remain relative
to the authored Markdown file. The resolved definition download omits `base_dir` and `include`.

Library files can define `sources`, `queries`, `charts`, `tables`, `parameters`, and `evidence`.
Both are checked against [`report.schema.json`](../src/querymd/report.schema.json); unknown
or misspelt settings stop the build with their location.
Reports list the files to include; library files cannot include other files.
Identical shared definitions merge. Conflicting names across library files stop the build.
Report values override library defaults. Chart and source overrides replace only the fields
you specify. A local query override replaces the whole SQL string. Parameters apply to
the whole report and can also be overridden with `--param NAME=VALUE`.

## Parameters

A parameter is a scalar (string, number, boolean, date or null) or a list of scalars of one type.
A parameter whose default is a list binds as a DuckDB list, so filter with
`IN (SELECT unnest($name))` or `list_contains($name, column)`:

```yaml
parameters:
  batches: [B001, B002]
queries:
  yields: |
    SELECT batch, yield FROM runs WHERE batch IN (SELECT unnest($batches))
```

Command-line values are read as the type of the declared default: `--param series=no` stays
the text `no` for a text parameter, `--param limit=5` becomes a number for a numeric one, and
dates use ISO format (`2026-01-31`). Booleans accept `true`/`false`, `yes`/`no`, `on`/`off` or `1`/`0`.
A parameter declared as `null` has no type to go by, so its value is read as YAML.

List parameters take comma-separated values (`--param batches=B003,B004`). Each item is read as
the type of the default's first item, or as YAML when the default list is empty. A single value
becomes a one-item list, and an empty value (`--param batches=`) an empty list. YAML list syntax
also works: `--param 'batches=[B003, B004]'`.

## Sources

Each source becomes a table named after it, except DuckDB sources, which attach a read-only
database under that name. The types are:

| `type` | `path` | Notes |
|---|---|---|
| `csv` | a file or glob pattern | Header row required. |
| `parquet` | a file or glob pattern | `data/**/*.parquet` reads a partitioned dataset. |
| `json` | a file or glob pattern | Newline-delimited JSON or a JSON array of objects. |
| `duckdb` | a database file | Attached read-only; query `name.schema.table`. |
| `iceberg` | a `.metadata.json` file, or a table directory | See below. |

A glob pattern must match at least one file. `**` matches any depth. Matching files are read
together as one table and must share their columns. Every source is read into memory when the
report builds, before SQL loses access to files.

For example:

```yaml
sources:
  history:
    type: duckdb
    path: data/warehouse.duckdb
queries:
  event_sample: |
    SELECT * FROM history.main.measurements LIMIT 20
```

The database example assumes a `measurements` table. Sources of any type can be combined
in one query.

### Iceberg tables

An Iceberg source reads one snapshot of a table. Point `path` at a metadata file to pin the
snapshot the report reads; a later commit to the table then does not change the report:

```yaml
sources:
  runs:
    type: iceberg
    path: lakehouse/lab/runs/metadata/00012-6b0c3f4e-2d1a-4b5e-9f7a-1c2d3e4f5a6b.metadata.json
```

A table directory also works when it has a `metadata/version-hint.text` (as Hadoop-style
catalogs write); the report then reads whichever snapshot the hint names when it builds, and
`--watch` rebuilds when the hint moves. Catalog-managed tables (REST, Glue, SQL catalogs) don't
keep a hint, so use the metadata file their catalog reports as current.

Iceberg sources need DuckDB's `iceberg` extension. Install the extra, which ships the extension
as a Python package so builds need no network:

```bash
uv sync --extra iceberg      # or: pip install 'querymd[iceberg]'
```

Without it, querymd falls back to `LOAD iceberg`, which DuckDB installs from its extension
repository on first use. The extension packages pin an exact DuckDB version, so installing the
extra may move DuckDB to the matching release. This version supports local sources. Extract data from external systems before
rendering; the framework does not run ingestion tools or refresh source files.

Queries contain one `SELECT`, including CTEs. Once declared sources are loaded, SQL cannot
read additional files, open network connections, or change database contents.
Queries must return unique column names and at most 100,000 rows. Aggregate large datasets
in SQL. Local report definitions and source databases must be trusted.

Chart types are `line`, `bar`, and `point`. Each chart names its `query`, `x`, and `y`;
optional settings are `series`, `title`, `subtitle`, `x_label`, `y_label`, and `y_format`.
Use `y_lower` and `y_upper` together to draw error bars from explicit quantitative fields,
for example `y_lower: lower_95:Q` and `y_upper: upper_95:Q`. Bounds must be finite and ordered.
Set both bounds to null to omit an interval. The framework does not calculate uncertainty;
the query supplies bounds, and the report must explain the statistical method.
Fields accept Vega-Lite shorthand suffixes `:N`, `:O`, `:Q`, and `:T` for nominal, ordinal,
quantitative, and temporal values. Without suffixes, x is ordinal, y is quantitative, and
series is nominal. The y axis defaults to `',.2~f'`: up to two decimals, without trailing
zeros. Use `y_format: '.1%'` for fractional rates or `',.2f'` for values already expressed as
percentages.

Four optional settings shape a built-in chart the way a report reads:

```yaml
charts:
  weekly_yield:
    query: weeks
    type: bar
    x: week:O
    y: mean_yield:Q
    x_format: '%-d %b'     # dates on the x axis as "2 Nov"
    highlight: last        # colour one x value (or the last row's) against grey
    labels: true           # write each value above its bar or point
    label_format: .1%
    headline:              # a number above the chart, shaped like a stats item
      label: This week
      value: summary.mean_yield
      format: .1%
      delta: summary.yield_change_pts
      delta_format: "{:.1f} pts"
      compare: vs. last week
```

`x_format` uses d3 time formats for dates (ISO dates on an ordinal axis are read as UTC, so
labels never shift a day) and d3 number formats otherwise. `highlight` cannot be combined with
`series`. A chart with a `headline` shows no title unless `title` is set.

### Vega-Lite charts

For anything the built-in types cannot draw (layers, reference lines, facets, heatmaps,
custom scales), give the chart a `vega_lite` spec instead of `type`, `x`, and `y`:

```yaml
charts:
  yield_with_target:
    query: yields
    vega_lite:
      title: Yield against target
      layer:
        - mark: bar
          encoding:
            x: {field: batch, type: nominal}
            y: {field: yield, type: quantitative}
        - mark: {type: rule, strokeDash: [4, 4]}
          encoding:
            y: {datum: 0.8}
```

The chart's query supplies the data, so the spec must not declare `data` or `datasets`
anywhere, including inside layers or lookups, and cannot use `url` settings or `image` marks,
which load files when the report is opened. That keeps the report self-contained.
The report theme supplies fonts, colours, and the light and dark variants. Anything set under
the spec's own `config` overrides the theme. Single-view specs default to 720 × 300 and fit
the page width when viewed; concatenated, faceted, and repeated specs keep their authored sizes.
`vega_lite` cannot be combined with the built-in chart settings. A report that overrides a library
chart's `vega_lite` replaces the whole spec.

## Tables

`{{ table:query_name }}` shows a query's rows as they are. Numeric columns are right-aligned,
and floating-point values print in their shortest exact form (`0.1 + 0.2` shows as `0.3`).

To label or format columns, define a table. The table's name defaults to its query's name, so
this formats `{{ table:yields }}`:

```yaml
tables:
  yields:
    columns:
      yield: {label: Yield, format: '.1%'}
      volume_l: ',.2f'
```

A column can also draw an inline bar, flag values past a threshold, or show a change as a
coloured pill:

```yaml
tables:
  lines:
    columns:
      mean_yield: {label: Mean yield, format: .1%, bar: 1, warn_below: 0.7}
      change_pts: {label: vs. last week, format: "{:+.1f} pts", delta: higher}
      seats: {bar: true, warn_above: 30}
```

`bar: true` scales bars to the largest value shown; a number such as `bar: 1` is a fixed
maximum, which suits rates. `warn_below` and `warn_above` colour the cell and its bar.
`delta` shows the value as a pill, green when it moves the good way (`higher` or `lower`) and
red when it doesn't; `neither` keeps it neutral. Negative numbers display with a true minus
sign everywhere in the report; downloads keep the raw values.

Set `limit` to show only the first rows of a long result; a note under the table gives the
total, and the CSV download keeps every row:

```yaml
tables:
  events:
    limit: 50
```

Set `query` to show a query under a different table name. A table may share its name only
with its own query. Formats use Python's format specification, which matches the chart
`y_format` syntax for the common cases (`,.2f`, `.1%`, `,d`). A format that does not fit a
value stops the build. Formatting changes only the HTML table; the CSV download keeps the
raw values.

## Values in the text

Quote a query result or a parameter anywhere in the Markdown, including headings, lists and
table cells, so written conclusions come from the same snapshot as the charts:

```markdown
Mean yield was {{ value:summary.mean_yield | .1% }} across {{ value:summary.runs }} batches
({{ param:batches }}), the latest started on {{ value:summary.latest | %d %b %Y }}.
```

`{{ value:query.column }}` reads one column of a query that returns exactly one row; any other
row count stops the build, so aggregate in SQL. `{{ param:name }}` shows a parameter's value,
with list items separated by commas. After `|`, an optional format uses the same Python format
specification as table columns; `%`-style date formats such as `%d %B %Y` apply to dates and
timestamps, which also works in table column formats. Null values show as `—`. Inside a
Markdown table, write the separator as `\|`. References inside code remain literal.

A parameter used only in the text counts as used, so it does not trigger an unused-parameter
warning. `querymd check` resolves every inline reference.

## Header and lead

The first `#` heading is the report's headline; write it as the conclusion ("Yields held, one
line needs attention.") rather than a topic. Two optional settings frame it:

```yaml
eyebrow: "Weekly report · {{ value:period.label }}"
tags:
  - {text: On target, status: good}
  - "{{ value:summary.batches }} batches"
```

`eyebrow` is a small line above the headline. `tags` are chips below it; a `status` of `good`,
`warn`, `bad` or `info` adds a coloured dot. Both may hold inline references. The first
paragraph after the headline is styled as the lead, so make it the summary a reader would
stop at.

## KPI strips

A `stats` definition is a strip of headline numbers, shown with `{{ stats:name }}`:

```yaml
stats:
  headline:
    - label: Mean yield
      value: summary.mean_yield        # a column of a single-row query
      format: .1%
      delta: summary.yield_change_pts  # optional: the change, as a pill
      delta_format: "{:.1f} pts"
      compare: vs. last week
      better: higher                   # higher (default), lower, or neither
      trend: weeks.mean_yield          # optional: a column of a multi-row query, as mini bars
```

The delta pill shows an arrow for the direction and the size of the change, green when the
change goes the `better` way, red when it does not, and neutral for `neither`. A change of
zero shows "No change". `trend` draws the last twelve values as bars, highlighting the latest.
`label` and `compare` may hold inline references. Stats defined in the report but never shown
warn like unused charts.

Formats here and in tables may also be templates with literal text: `"{:.1f} pts"` or
`"{:,.0f} L"`.

## Callouts, cards and chips

A callout sets a finding apart. The first word after `callout` is its kind (`info`, `good`,
`warn` or `bad`, defaulting to `info`) and the rest is its title, which may hold inline
references. A bold first paragraph reads as the callout's heading, and a table inside runs
flush to its edges:

```markdown
::: callout warn At risk
**Line E has been below 70% for two weeks**

Check the feed lot before next week's starts.

{{ table:at_risk }}
:::
```

Card grids lay short findings side by side; use four colons on the outer fence so the inner
`:::` blocks nest:

```markdown
:::: cards
::: card
#### Line B recovered after the media change

Mean yield rose to {{ value:recovered.now | .1% }}.

[Deviations {{ value:recovered.deviations_before }} → {{ value:recovered.deviations_now }}]{.chip}
:::
::::
```

`[text]{.chip}` makes a chip anywhere in the text; add `.good`, `.warn`, `.bad` or `.info` for a
status dot, or use `[+4 pts]{.good}` alone for a coloured pill. Only these classes and `.muted`
are allowed: anything else stops the build, and no other attributes are accepted.

## Composition

Place `{{ chart:name }}` or `{{ table:name }}` on a separate paragraph in the Markdown
body. References inside code remain literal. Raw HTML in Markdown is disabled.
Several charts and tables can share a named query. Every query result is exported, even
when it is not embedded in the report. Built-in chart tooltips include the columns returned
by their query.

Only charts the body references are rendered, so libraries can hold many charts at no cost.
A chart, table, or parameter defined in the report itself but never used prints a warning:
an unreferenced chart or table, or a parameter no query reads. Definitions from libraries
never warn. `--strict` turns these warnings into errors, and the previous report is kept.

The HTML file goes beside the Markdown definition, or at the `--output` file path.
A successful build replaces only a file previously generated by this renderer.
A failed build preserves the previous report. The authored Markdown and source files stay unchanged.

The embedded `provenance.json` download records parameters, queries, source paths and metadata, evidence and library hashes,
dependency versions, the renderer hash (covering the renderer module and its CSS, JavaScript and fonts,
with a per-file breakdown), and the report-definition hash. CSV, Parquet and JSON files receive
SHA-256 hashes, one per file for glob patterns along with the pattern itself. Iceberg sources
record the metadata file's hash, the table location and the snapshot ID; Iceberg data files are
immutable once written, so the metadata file identifies the data. DuckDB files use size and
modification time to avoid hashing multi-gigabyte databases; that is a change indicator, not a
content-integrity guarantee. Optional `evidence`
paths capture supporting input manifests or extractor version files.

`--pdf` prints the finished HTML with a headless Chrome, Chromium or Edge, driven over the
DevTools protocol, so the PDF is exactly the report's print layout: light static charts,
formatted tables and inline values. Each page's footer repeats the title and snapshot hash. The
PDF records no extra provenance of its own; the snapshot hash ties it to the HTML report and its
`provenance.json`.

When `SOURCE_DATE_EPOCH` is set, `built_at` uses it instead of the clock, so the same inputs build
byte-identical reports.

Narrative conclusions remain authored text. The `snapshot` value in `provenance.json`
identifies the parameters, queries, and recorded source evidence used for the report.
The **Resolved definition** download combines the selected library definitions and report
overrides into one Markdown file, with the effective parameter values and resolved source paths.
