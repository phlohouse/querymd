"""Render parameterized SQL and chart definitions as one standalone HTML report."""

import argparse
import base64
import csv
from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import html
import importlib.metadata
import io
import json
import math
from pathlib import Path
import re
import tempfile

import altair as alt
import duckdb
from markdown_it import MarkdownIt
import vl_convert
import yaml


NAME = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*\Z")
REFERENCE = re.compile(r"\{\{\s*(chart|table):([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")
ASSETS = Path(__file__).parent / "assets"
# Interfere-inspired categorical colours stay consistent across light and dark charts.
PALETTE = ["#0090ff", "#f76b15", "#30a46c", "#ab6400", "#d6409f", "#00a2c7", "#6e56cf", "#8d8d8d"]


def named(value: str) -> str:
    if not isinstance(value, str) or not NAME.fullmatch(value):
        raise ValueError(f"Invalid name: {value!r}; use letters, digits and underscores")
    return value


def mapping(value: object, label: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a mapping")
    return value


def parse_report(text: str) -> tuple[dict, str]:
    match = re.match(r"\A\s*```report\s*\n(.*?)\n```[^\S\n]*(?:\n|$)", text, re.S)
    if not match:
        raise ValueError("Start the Markdown file with a fenced ```report YAML block")
    config = mapping(yaml.safe_load(match[1]), "Report configuration")
    for key in ("sources", "queries", "charts", "parameters"):
        mapping(config.get(key, {}), key)
    return config, text[match.end():]


def compose_report(config: dict, base: Path) -> tuple[dict, list]:
    includes = config.get("include", [])
    if not isinstance(includes, list) or any(not isinstance(path, str) for path in includes):
        raise ValueError("include must be a list of YAML file paths")
    merged = {key: {} for key in ("sources", "queries", "charts", "parameters")}
    merged["evidence"] = []
    definitions = []
    owners = {}

    def merge(definition: dict, directory: Path, origin: str, *, local: bool) -> None:
        for key in ("sources", "queries", "charts", "parameters"):
            for name, value in mapping(definition.get(key, {}), f"{origin}: {key}").items():
                named(name)
                if key in {"sources", "charts"}:
                    value = dict(mapping(value, f"{origin}: {key}.{name}"))
                if key == "sources" and "path" in value:
                    value["path"] = str((directory / value["path"]).resolve())
                existing = merged[key]
                if name in existing and not local and existing[name] != value:
                    raise ValueError(f"Conflicting {key}.{name} in {owners[key, name]} and {origin}; "
                                     "use distinct names or share one definition")
                if local and name in existing and key in {"sources", "charts"}:
                    value = existing[name] | value
                existing[name] = value
                owners[key, name] = origin
        evidence = definition.get("evidence", [])
        if not isinstance(evidence, list) or any(not isinstance(path, str) for path in evidence):
            raise ValueError(f"{origin}: evidence must be a list of file paths")
        for path in evidence:
            path = str((directory / path).resolve(strict=True))
            if path not in merged["evidence"]:
                merged["evidence"].append(path)

    for filename in includes:
        path = (base / filename).resolve(strict=True)
        text = path.read_text(encoding="utf-8")
        definition = mapping(yaml.safe_load(text), str(path))
        if "include" in definition:
            raise ValueError(f"{path}: library definitions cannot include other files")
        merge(definition, path.parent, str(path), local=False)
        definitions.append({"path": str(path), "sha256": hashlib.sha256(text.encode()).hexdigest()})
    merge(config, base, "report", local=True)
    for key in ("sources", "queries"):
        if not merged[key]:
            raise ValueError(f"{key} must not be empty after including library definitions")
    return config | merged, definitions


def fingerprint(path: Path, *, hash_content: bool) -> dict:
    stat = path.stat()
    record = {"path": str(path), "bytes": stat.st_size, "mtime_ns": stat.st_mtime_ns}
    if hash_content:
        with path.open("rb") as handle:
            record["sha256"] = hashlib.file_digest(handle, "sha256").hexdigest()
    return record


def load_sources(connection: duckdb.DuckDBPyConnection, sources: dict, base: Path) -> dict:
    records = {}
    for name, source in sources.items():
        named(name)
        source = mapping(source, f"Source {name}")
        path = (base / source["path"]).resolve(strict=True)
        if source.get("type") not in {"csv", "duckdb"}:
            raise ValueError(f"Source {name}: type must be csv or duckdb")
        before = fingerprint(path, hash_content=source["type"] == "csv")
        if source["type"] == "csv":
            connection.read_csv(str(path), header=True).create(name)
        else:
            # ATTACH does not support bound paths; escape the SQL literal and validate the alias.
            literal = str(path).replace("'", "''")
            connection.execute(f'ATTACH \'{literal}\' AS "{name}" (READ_ONLY)')
        if before != fingerprint(path, hash_content=source["type"] == "csv"):
            raise ValueError(f"Source changed while loading: {path}")
        records[name] = before | {"type": source["type"]}
    connection.execute("SET enable_external_access = false")
    connection.execute("SET lock_configuration = true")
    return records


def json_value(value: object) -> object:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def query_rows(connection: duckdb.DuckDBPyConnection, sql: str, parameters: dict) -> tuple[list, list]:
    statements = connection.extract_statements(sql)
    if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
        raise ValueError("Each query must contain exactly one SELECT statement")
    required = statements[0].named_parameters
    missing = required - parameters.keys()
    if missing:
        raise ValueError(f"Missing query parameters: {', '.join(sorted(missing))}")
    cursor = connection.execute(sql, {key: parameters[key] for key in required})
    columns = [column[0] for column in cursor.description]
    if len(set(columns)) != len(columns):
        raise ValueError("Query columns must have unique names; add SQL aliases")
    # shortcut: results fit in memory, use streaming exports for reports above 100,000 rows.
    rows = cursor.fetchmany(100_001)
    if len(rows) > 100_000:
        raise ValueError("Report query exceeds 100,000 rows; aggregate or filter it in SQL")
    return columns, [dict(zip(columns, map(json_value, row))) for row in rows]


def chart_spec(settings: dict, columns: list, rows: list, *, dark: bool = False) -> dict:
    palette = PALETTE
    kind = settings.get("type", "line")
    if kind not in {"line", "bar", "point"}:
        raise ValueError(f"Unsupported chart type: {kind}; use line, bar or point")

    def field(value: str, default: str) -> tuple[str, str]:
        parts = value.rsplit(":", 1)
        types = {"N": "nominal", "O": "ordinal", "Q": "quantitative", "T": "temporal"}
        name, dtype = (parts[0], types.get(parts[1])) if len(parts) == 2 else (value, default)
        if name not in columns or dtype is None:
            raise ValueError(f"Invalid chart field: {value}")
        return name, dtype

    x, xt = field(settings["x"], "ordinal")
    y, yt = field(settings["y"], "quantitative")
    tooltip = []
    for column in columns:
        sample = next((row[column] for row in rows if row[column] is not None), None)
        dtype = "quantitative" if isinstance(sample, (int, float)) else "nominal"
        tooltip.append(alt.Tooltip(field=column, type=dtype))
    chart = alt.Chart(alt.Data(values=rows))
    if kind == "line":
        chart = chart.mark_line(point=True)
    elif kind == "bar":
        chart = chart.mark_bar()
    else:
        chart = chart.mark_point()
    encoding = {
        "x": alt.X(field=x, type=xt, title=settings.get("x_label", x),
                   axis=alt.Axis(labelAngle=0, labelOverlap=True)),
        "y": alt.Y(field=y, type=yt, title=settings.get("y_label", y),
                   axis=alt.Axis(format=settings.get("y_format", ",.2f"))),
        "tooltip": tooltip,
    }
    if "series" in settings:
        series, st = field(settings["series"], "nominal")
        domain = sorted({row[series] for row in rows if row[series] is not None}, key=str)
        encoding["color"] = alt.Color(field=series, type=st, scale=alt.Scale(domain=domain, range=palette))
        if kind == "bar" and series != x:
            encoding["xOffset"] = alt.XOffset(field=series, type=st)
    else:
        encoding["color"] = alt.value(palette[0])
    chart = chart.encode(**encoding).properties(width=720, height=300,
        title=alt.TitleParams(settings.get("title", y), subtitle=settings.get("subtitle", "")))
    # Shared chart typography, colours, and geometry.
    labels = "#b4b4b4" if dark else "#202020"
    grid = "#3a3a3a" if dark else "#e8e8e8"
    return chart.configure(
        background="#1B1B1B" if dark else "white", font="Inter Variable", padding=12,
        view={"stroke": None},
        title={"anchor": "start", "fontSize": 16, "fontWeight": 600, "color": "#eeeeee" if dark else "#202020",
               "subtitleFontSize": 12, "subtitleColor": "#b4b4b4" if dark else "#646464", "offset": 14},
        axis={"labelColor": labels, "labelFontSize": 11, "titleColor": "#b4b4b4" if dark else "#646464",
              "titleFontSize": 11, "titleFontWeight": 400, "gridColor": grid,
              "domain": False, "tickColor": "#646464" if dark else "#e8e8e8", "labelPadding": 6},
        legend={"orient": "top", "title": None, "labelFontSize": 11, "labelColor": labels},
        range={"category": palette}, line={"strokeWidth": 2.5},
        point={"filled": True, "size": 60}, bar={"cornerRadiusEnd": 3},
    ).to_dict()


def table_html(columns: list, rows: list) -> str:
    head = "".join(f"<th scope='col'>{html.escape(str(column))}</th>" for column in columns)
    body = "".join("<tr>" + "".join(
        f"<td>{html.escape(str(row[column])) if row[column] is not None else '—'}</td>"
        for column in columns) + "</tr>" for row in rows)
    return f'<div class="wide"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def download(name: str, mime: str, data: bytes, label: str) -> str:
    encoded = base64.b64encode(data).decode("ascii")
    return (f'<a href="data:{mime};base64,{encoded}" download="{html.escape(name, quote=True)}">'
            f'{html.escape(label)}</a>')


def workings(sql: str, link: str) -> str:
    return (f'<details class="workings"><summary>Query and data</summary>'
            f'<pre><code>{html.escape(sql)}</code></pre>'
            f'{link}</details>')


def build(report: Path, output: Path, overrides: dict) -> Path:
    report = report.resolve(strict=True)
    text = report.read_text(encoding="utf-8")
    config, body = parse_report(text)
    config, definitions = compose_report(config, report.parent)
    unknown = overrides.keys() - config.get("parameters", {}).keys()
    if unknown:
        raise ValueError(f"Unknown report parameters: {', '.join(sorted(unknown))}")
    parameters = config.get("parameters", {}) | overrides
    for name, value in parameters.items():
        named(name)
        if not isinstance(value, (str, int, float, bool, date, type(None))):
            raise ValueError(f"Parameter {name} must be a scalar")
    output = output.resolve()
    if output.suffix.lower() != ".html" or output.is_dir() or output == report:
        raise ValueError("Output must be an HTML file separate from the report definition")
    generator = '<meta name="generator" content="markdown-report-v1">'
    if output.exists():
        with output.open(encoding="utf-8") as handle:
            if generator not in handle.read(4096):
                raise ValueError(f"Refusing to replace a file not generated by this renderer: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".report-") as temporary:
        staged = Path(temporary) / "report.html"
        results = {}
        csv_links = {}
        with duckdb.connect() as connection:
            sources = load_sources(connection, config["sources"], report.parent)
            for source in sources.values():
                if Path(source["path"]) == output:
                    raise ValueError("Output must not replace an input source")
            connection.execute("BEGIN TRANSACTION")
            for name, sql in config["queries"].items():
                named(name)
                if not isinstance(sql, str):
                    raise ValueError(f"Query {name} must be a SQL string")
                try:
                    columns, rows = query_rows(connection, sql, parameters)
                except (duckdb.Error, ValueError) as error:
                    raise ValueError(f"Query {name}: {error}") from error
                results[name] = (columns, rows)
                buffer = io.StringIO(newline="")
                writer = csv.DictWriter(buffer, fieldnames=columns)
                writer.writeheader()
                writer.writerows(rows)
                csv_links[name] = download(f"{name}.csv", "text/csv", buffer.getvalue().encode(),
                                           f"Download {name}.csv")
            connection.execute("COMMIT")
        evidence = []
        for path in config.get("evidence", []):
            path = (report.parent / path).resolve(strict=True)
            if path == output:
                raise ValueError("Output must not replace an evidence file")
            evidence.append(fingerprint(path, hash_content=True))
        snapshot = {"sources": sources, "parameters": parameters, "queries": config["queries"],
                    "evidence": evidence, "definitions": definitions}
        digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True, default=str).encode()).hexdigest()
        chart_html = {}
        specs = {}
        dark_specs = {}
        vl_convert.register_font_directory(str(ASSETS / "fonts"))
        for name, settings in config.get("charts", {}).items():
            named(name)
            settings = mapping(settings, f"Chart {name}")
            query = settings["query"]
            if query not in results:
                raise ValueError(f"Chart {name}: unknown query {query}")
            columns, rows = results[query]
            variants = {}
            for theme, dark in [("light", False), ("dark", True)]:
                spec = chart_spec(settings, columns, rows, dark=dark)
                (dark_specs if dark else specs)[name] = spec
                png = download(f"{name}.png", "image/png", vl_convert.vegalite_to_png(spec, scale=2), "PNG")
                svg = vl_convert.vegalite_to_svg(spec)
                svg_link = download(f"{name}.svg", "image/svg+xml", svg.encode(), "SVG")
                variants[theme] = (f'<div class="theme-{theme}">{svg}</div>',
                                   f'<span class="theme-{theme}">{png} · {svg_link}</span>')
            empty = '<p class="notice">No observations match this query.</p>' if not rows else ""
            chart_html[name] = (f'<figure><div class="viz" data-chart="{name}">'
                                f'{variants["light"][0]}{variants["dark"][0]}</div>{empty}'
                                f'<figcaption>{variants["light"][1]}{variants["dark"][1]}</figcaption></figure>' +
                                workings(config["queries"][query], csv_links[query]))
        md = MarkdownIt("commonmark", {"html": False}).enable("table")
        tokens = md.parse(body)
        # Resolve whole paragraphs, leaving code fences and inline code literal.
        for index, token in enumerate(tokens):
            if token.type != "inline" or not REFERENCE.fullmatch(token.content.strip()):
                continue
            if tokens[index - 1].type != "paragraph_open":
                continue
            kind, name = REFERENCE.fullmatch(token.content.strip()).groups()
            if kind == "chart":
                if name not in chart_html:
                    raise ValueError(f"Unknown chart reference: {name}")
                replacement = chart_html[name]
            else:
                if name not in results:
                    raise ValueError(f"Unknown table reference: {name}")
                replacement = table_html(*results[name]) + workings(config["queries"][name], csv_links[name])
            tokens[index - 1].hidden = tokens[index + 1].hidden = True
            token.type, token.tag, token.content, token.children = "html_block", "", replacement, None
        rendered = md.renderer.render(tokens, md.options, {})
        provenance = snapshot | {
            "generator": "markdown-report-v1", "snapshot": digest,
            "built_at": datetime.now(timezone.utc).isoformat(),
            "report_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "renderer_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "versions": {name: importlib.metadata.version(name) for name in
                         ["duckdb", "altair", "vl-convert-python", "PyYAML", "markdown-it-py"]},
        }
        provenance_link = download("provenance.json", "application/json",
                                   json.dumps(provenance, indent=2, default=str).encode(), "Sources and parameters")
        definition_link = download("report.md", "text/markdown", text.encode(), "Report definition")
        resolved = {key: value for key, value in config.items() if key != "include"} | {"parameters": parameters}
        resolved_text = "```report\n" + yaml.safe_dump(resolved, sort_keys=False) + "```\n\n" + body
        resolved_link = download("resolved-report.md", "text/markdown", resolved_text.encode(), "Resolved definition")
        css = (ASSETS / "report.css").read_text(encoding="utf-8")
        for font in (ASSETS / "fonts").glob("*.woff2"):
            encoded = base64.b64encode(font.read_bytes()).decode("ascii")
            css = css.replace(f'url("fonts/{font.name}")', f'url("data:font/woff2;base64,{encoded}")')
        licenses = " · ".join(download(path.name, "text/plain", path.read_bytes(), path.stem)
                              for path in sorted((ASSETS / "fonts").glob("*-OFL.txt")))
        data_links = " · ".join(csv_links.values())
        script = (ASSETS / "report.js").read_text(encoding="utf-8")
        spec_json = json.dumps(specs).replace("<", "\\u003c")
        dark_spec_json = json.dumps(dark_specs).replace("<", "\\u003c")
        title = html.escape(str(config.get("title", report.stem)))
        vega_script = ""
        if specs:
            bundle = vl_convert.javascript_bundle(vl_version="5.20")
            encoded = base64.b64encode(bundle.encode()).decode("ascii")
            vega_script = f'<script src="data:text/javascript;base64,{encoded}"></script>'
        page = (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
                f'<meta name="viewport" content="width=device-width,initial-scale=1">'
                f'{generator}<title>{title}</title><style>{css}</style></head><body><main>'
                f'{rendered}<footer>Snapshot <code>{digest[:12]}</code> · '
                f'{provenance_link} · {definition_link} · {resolved_link}'
                f'<details><summary>Data and font licenses</summary>{data_links}<p>{licenses}</p></details>'
                '</footer></main>'
                f'<script type="application/json" id="chart-specs">{spec_json}</script>'
                f'<script type="application/json" id="chart-dark-specs">{dark_spec_json}</script>'
                f'{vega_script}<script>{script}</script></body></html>')
        staged.write_text(page, encoding="utf-8")
        staged.replace(output)
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--output", type=Path, help="HTML output file; defaults to the report's name with an .html extension")
    parser.add_argument("--param", action="append", default=[], metavar="NAME=VALUE")
    args = parser.parse_args()
    try:
        overrides = {}
        for assignment in args.param:
            if "=" not in assignment:
                raise ValueError("--param requires NAME=VALUE")
            name, value = assignment.split("=", 1)
            overrides[name] = yaml.safe_load(value)
        print(build(args.report, args.output or args.report.with_suffix(".html"), overrides))
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError, duckdb.Error) as error:
        parser.exit(1, f"Report failed: {error}\n")


if __name__ == "__main__":
    main()
