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

Named CSV sources become tables. DuckDB sources attach read-only databases; for example:

```yaml
sources:
  history:
    type: duckdb
    path: data/warehouse.duckdb
queries:
  event_sample: |
    SELECT * FROM history.main.measurements LIMIT 20
```

The database example assumes a `measurements` table. CSV and DuckDB sources can be combined
in one query. This version supports local sources. Extract data from external systems before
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
series is nominal. Use `y_format: '.1%'` for fractional rates or `',.2f'` for values already
expressed as percentages.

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
with a per-file breakdown), and the report-definition hash. CSV files receive
SHA-256 hashes. DuckDB files use size and modification time to avoid hashing multi-gigabyte
databases; that is a change indicator, not a content-integrity guarantee. Optional `evidence`
paths capture supporting input manifests or extractor version files.

When `SOURCE_DATE_EPOCH` is set, `built_at` uses it instead of the clock, so the same inputs build
byte-identical reports.

Narrative conclusions remain authored text. The `snapshot` value in `provenance.json`
identifies the parameters, queries, and recorded source evidence used for the report.
The **Resolved definition** download combines the selected library definitions and report
overrides into one Markdown file, with the effective parameter values and resolved source paths.
