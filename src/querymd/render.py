"""Render parameterized SQL and chart definitions as one standalone HTML report."""

import argparse
import base64
import copy
import csv
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
import glob
import hashlib
import html
import importlib
import importlib.metadata
import io
import json
import math
import os
from pathlib import Path
import re
import select
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Protocol
import urllib.parse
import warnings

import altair as alt
import duckdb
import jsonschema
from markdown_it import MarkdownIt
from markdown_it.token import Token
from mdit_py_plugins.attrs import attrs_plugin
from mdit_py_plugins.container import container_plugin
import vl_convert
import yaml


NAME = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*\Z")
# Inline references: {{ value:query.column }} or {{ param:name }}, each with an optional `| format`.
INLINE = re.compile(r"\{\{\s*(value|param):([a-zA-Z_][a-zA-Z0-9_]*)(?:\.([^\s|{}]+))?\s*"
                    r"(?:\|\s*([^{}]*?)\s*)?\}\}")
REFERENCE = re.compile(r"\{\{\s*(chart|table|stats):([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")
ASSETS = Path(__file__).parent / "assets"
SCHEMA = Path(__file__).parent / "report.schema.json"
DEFINITIONS = ("sources", "queries", "charts", "tables", "stats", "parameters")
FILE_SOURCES = {"csv", "parquet", "json"}
SOURCE_TYPES = FILE_SOURCES | {"duckdb", "iceberg"}
GLOB_CHARACTERS = re.compile(r"[*?\[]")
SCALARS = (str, int, float, bool, date, type(None))
BUILT_IN_CHART_FIELDS = {
    "type", "x", "y", "series", "title", "subtitle", "x_label", "y_label", "y_format", "y_lower", "y_upper",
    "x_format", "highlight", "labels", "label_format",
}
ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}([T ][\d:.]+)?\Z")
# Build-time images and the browser bundle compile with the Vega-Lite version Altair emits.
VEGA_LITE = ".".join(alt.SCHEMA_VERSION.lstrip("v").split(".")[:2])
# Characters left literal in percent-encoded data URLs; all are safe inside a double-quoted attribute.
URL_SAFE = ",.-_:;/=+!*()~$@?' "
# Above this many rows a vector fallback outweighs its chart; the print fallback becomes a PNG.
STATIC_SVG_ROWS = 5_000
# Rows one query may return.
MAX_ROWS = 100_000
GENERATOR = '<meta name="generator" content="querymd-v1">'
# Reports written before the rename may still be replaced.
GENERATOR_MARKERS = (GENERATOR, '<meta name="generator" content="markdown-report-v1">')
COMPOSITE_CHART_KEYS = {"concat", "hconcat", "vconcat", "facet", "repeat"}
# A unit spec with one of these encodings is a facet too: its width is per panel, not the whole chart.
FACET_ENCODINGS = {"row", "column", "facet"}
# Cells in a column with text longer than this wrap; every other cell stays on one line.
WRAP_CELL_CHARACTERS = 40
# Interfere-inspired categorical colours stay consistent across light and dark charts.
# Blue then charcoal, as in a highlighted-against-neutral chart; the rest stay distinct and calm.
PALETTE = ["#2f6fde", "#4a4a4f", "#e0823d", "#3a9b67", "#8b6fe0", "#2aa3b5", "#d1609f", "#a3a3a8"]
DARK_PALETTE = ["#6ea4ff", "#c9c9ce", "#f0a35b", "#4cc38a", "#a991f5", "#4fc3d4", "#ec85bd", "#7a7a80"]


class UnusedDefinitionWarning(UserWarning):
    """A chart, table or parameter defined in the report itself is never used."""


def named(value: str) -> str:
    if not isinstance(value, str) or not NAME.fullmatch(value):
        raise ValueError(f"Invalid name: {value!r}; use letters, digits and underscores")
    return value


def mapping(value: object, label: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a mapping")
    return value


def validate_definition(definition: dict, origin: str) -> None:
    """Check a report block or library file against report.schema.json, naming every problem."""
    validator = jsonschema.Draft202012Validator(json.loads(SCHEMA.read_text(encoding="utf-8")))
    # YAML dates are not JSON types; compare their text form, as the schema documents strings.
    document = json.loads(json.dumps(definition, default=str))
    problems = sorted(validator.iter_errors(document), key=lambda error: [str(part) for part in error.path])
    if problems:
        lines = [f"{'.'.join(str(part) for part in error.path) or '(top level)'}: {error.message}"
                 for error in problems]
        raise ValueError(f"{origin} does not match the report schema:\n  " + "\n  ".join(lines))


def parse_report(text: str) -> tuple[dict, str]:
    match = re.match(r"\A\s*```report\s*\n(.*?)\n```[^\S\n]*(?:\n|$)", text, re.S)
    if not match:
        raise ValueError("Start the Markdown file with a fenced ```report YAML block")
    config = mapping(yaml.safe_load(match[1]), "Report configuration")
    for key in DEFINITIONS:
        mapping(config.get(key, {}), key)
    validate_definition(config, "The report block")
    return config, text[match.end():]


def inside(path: Path, root: Path | None, origin: str) -> Path:
    """Refuse a file outside root, when the caller set one."""
    if root is not None and not path.is_relative_to(root):
        raise ValueError(f"{origin}: a file outside {root.name} cannot be used")
    return path


def shown(path: Path, root: Path | None) -> str:
    """The path as provenance records it: relative to root, when the caller set one."""
    return str(path if root is None else path.relative_to(root))


def compose_report(config: dict, base: Path, root: Path | None = None) -> tuple[dict, list]:
    includes = config.get("include", [])
    if not isinstance(includes, list) or any(not isinstance(path, str) for path in includes):
        raise ValueError("include must be a list of YAML file paths")
    include_base = base / config.get("base_dir", ".")
    merged = {key: {} for key in DEFINITIONS}
    merged["evidence"] = []
    definitions = []
    owners = {}

    def merge(definition: dict, directory: Path, origin: str, *, local: bool) -> None:
        for key in DEFINITIONS:
            for name, value in mapping(definition.get(key, {}), f"{origin}: {key}").items():
                named(name)
                if key in {"sources", "charts", "tables"}:
                    value = dict(mapping(value, f"{origin}: {key}.{name}"))
                if key == "sources" and "path" in value:
                    value["path"] = str((directory / value["path"]).resolve())
                existing = merged[key]
                if name in existing and not local and existing[name] != value:
                    raise ValueError(f"Conflicting {key}.{name} in {owners[key, name]} and {origin}; "
                                     "use distinct names or share one definition")
                if local and name in existing and key in {"sources", "charts", "tables"}:
                    value = existing[name] | value
                existing[name] = value
                owners[key, name] = origin
        evidence = definition.get("evidence", [])
        if not isinstance(evidence, list) or any(not isinstance(path, str) for path in evidence):
            raise ValueError(f"{origin}: evidence must be a list of file paths")
        for path in evidence:
            path = str(inside((directory / path).resolve(), root, f"{origin}: evidence {path}").resolve(strict=True))
            if path not in merged["evidence"]:
                merged["evidence"].append(path)

    for filename in includes:
        path = inside((include_base / filename).resolve(), root, f"include {filename}").resolve(strict=True)
        text = path.read_text(encoding="utf-8")
        definition = mapping(yaml.safe_load(text), shown(path, root))
        validate_definition(definition, shown(path, root))
        if "include" in definition or "base_dir" in definition:
            raise ValueError(f"{path}: library definitions cannot include other files or set base_dir")
        merge(definition, path.parent, shown(path, root), local=False)
        definitions.append({"path": shown(path, root), "sha256": hashlib.sha256(text.encode()).hexdigest()})
    merge(config, base, "report", local=True)
    if not merged["queries"]:
        raise ValueError("queries must not be empty after including library definitions")
    return config | merged, definitions


def converted(name: str, text: str, default: object) -> object:
    """Convert command-line text to the type of the declared default."""
    try:
        if isinstance(default, bool):
            words = {"true": True, "yes": True, "on": True, "1": True,
                     "false": False, "no": False, "off": False, "0": False}
            if text.strip().lower() not in words:
                raise ValueError("expected true or false")
            return words[text.strip().lower()]
        if isinstance(default, int):
            return int(text)
        if isinstance(default, float):
            return float(text)
        if isinstance(default, datetime):
            return datetime.fromisoformat(text.strip())
        if isinstance(default, date):
            return date.fromisoformat(text.strip())
    except ValueError as error:
        raise ValueError(f"Parameter {name}: cannot read {text!r} as {type(default).__name__}: {error}") from None
    if default is None:
        # No declared type to go by: read the text as a YAML scalar.
        return yaml.safe_load(text)
    return text


def parameter_value(name: str, value: object, default: object) -> object:
    """Validate a parameter, converting text overrides to the declared default's type.

    List parameters accept lists, comma-separated text, or YAML list text such as `[a, b]`.
    """
    if isinstance(default, list) and not isinstance(value, list):
        item_default = default[0] if default else None
        if value is None or value == "":
            value = []
        elif isinstance(value, str) and value.lstrip().startswith("["):
            value = yaml.safe_load(value)
        elif isinstance(value, str):
            value = [converted(name, item.strip(), item_default) for item in value.split(",")]
        else:
            value = [value]
    elif isinstance(value, str) and not isinstance(default, (str, list)):
        value = converted(name, value, default)
    if not isinstance(value, list):
        if not isinstance(value, SCALARS):
            raise ValueError(f"Parameter {name} must be a scalar or a list of scalars")
        return value
    kinds = set()
    for item in value:
        if not isinstance(item, SCALARS) or isinstance(item, list):
            raise ValueError(f"Parameter {name} must be a scalar or a list of scalars")
        if item is not None:
            numeric = isinstance(item, (int, float)) and not isinstance(item, bool)
            kinds.add("number" if numeric else type(item).__name__)
    if len(kinds) > 1:
        raise ValueError(f"Parameter {name} mixes value types ({', '.join(sorted(kinds))}); "
                         "list items must share one type")
    return value


def fingerprint(path: Path, *, hash_content: bool) -> dict:
    stat = path.stat()
    record = {"path": str(path), "bytes": stat.st_size, "mtime_ns": stat.st_mtime_ns}
    if hash_content:
        with path.open("rb") as handle:
            record["sha256"] = hashlib.file_digest(handle, "sha256").hexdigest()
    return record


def iceberg_metadata(path: Path) -> Path:
    """The metadata file an Iceberg source reads, which pins one snapshot of the table."""
    if path.is_file():
        if not path.name.endswith(".metadata.json"):
            raise ValueError(f"Iceberg path must be a table directory or a .metadata.json file: {path}")
        return path
    hint = path / "metadata" / "version-hint.text"
    if not hint.is_file():
        raise ValueError(f"Iceberg table {path} has no metadata/version-hint.text; set path to a specific "
                         "metadata/*.metadata.json file, which also pins the snapshot the report reads")
    version = hint.read_text(encoding="utf-8").strip()
    metadata = path / "metadata" / (version if version.endswith(".metadata.json") else f"v{version}.metadata.json")
    return metadata.resolve(strict=True)


def source_files(source: dict, base: Path) -> list[Path]:
    """The files a source reads: every match of a glob pattern, or the metadata file of an Iceberg table."""
    text = source["path"]
    if source.get("type") in FILE_SOURCES and GLOB_CHARACTERS.search(text):
        pattern = text if Path(text).is_absolute() else str(base / text)
        matches = sorted({Path(match).resolve() for match in glob.glob(pattern, recursive=True)
                          if Path(match).is_file()})
        if not matches:
            raise ValueError(f"No files match {text}")
        return matches
    path = (base / text).resolve(strict=True)
    return [iceberg_metadata(path)] if source.get("type") == "iceberg" else [path]


def load_extension(connection: duckdb.DuckDBPyConnection, name: str) -> None:
    """Load a DuckDB extension from its PyPI package when installed, else from DuckDB's own repository."""
    try:
        package = importlib.import_module(f"duckdb_extension_{name}")
    except ImportError:
        package = None
    if package is not None:
        binary = Path(package.__file__).parent / "extensions" / f"v{duckdb.__version__}" / f"{name}.duckdb_extension"
        if not binary.is_file():
            installed = importlib.metadata.version(f"duckdb-extension-{name}")
            raise ValueError(f"duckdb-extension-{name} {installed} does not match DuckDB {duckdb.__version__}; "
                             f"install duckdb-extension-{name}=={duckdb.__version__}")
        connection.execute(f"LOAD '{str(binary).replace(chr(39), chr(39) * 2)}'")
        return
    try:
        connection.execute(f"LOAD {name}")
    except duckdb.Error as error:
        raise ValueError(f"Iceberg sources need DuckDB's {name} extension; install querymd[iceberg] "
                         f"or run INSTALL {name} in DuckDB once ({error})") from error


def source_record(source: dict, files: list[Path], kind: str) -> dict:
    hashed = kind in FILE_SOURCES | {"iceberg"}
    prints = [fingerprint(path, hash_content=hashed) for path in files]
    if kind == "iceberg":
        metadata = json.loads(files[0].read_text(encoding="utf-8"))
        return prints[0] | {"type": kind, "table": metadata.get("location"),
                            "snapshot_id": metadata.get("current-snapshot-id")}
    if len(files) == 1 and not GLOB_CHARACTERS.search(source["path"]):
        return prints[0] | {"type": kind}
    return {"type": kind, "pattern": source["path"], "files": prints}


def record_paths(record: dict) -> list[Path]:
    return [Path(item["path"]) for item in record.get("files", [record])]


def load_sources(connection: duckdb.DuckDBPyConnection, sources: dict, base: Path) -> dict:
    records = {}
    for name, source in sources.items():
        named(name)
        source = mapping(source, f"Source {name}")
        if "path" not in source:
            raise ValueError(f"Source {name}: missing required field path")
        kind = source.get("type")
        if kind not in SOURCE_TYPES:
            raise ValueError(f"Source {name}: type must be one of {', '.join(sorted(SOURCE_TYPES))}")
        files = source_files(source, base)
        before = source_record(source, files, kind)
        paths = [str(path) for path in files]
        # Every source is read into memory before external access is switched off below.
        if kind == "csv":
            connection.read_csv(paths, header=True).create(name)
        elif kind == "parquet":
            connection.read_parquet(paths).create(name)
        elif kind == "json":
            connection.read_json(paths).create(name)
        elif kind == "iceberg":
            load_extension(connection, "avro")
            load_extension(connection, "iceberg")
            connection.execute(f'CREATE TABLE "{name}" AS SELECT * FROM iceberg_scan($metadata)',
                               {"metadata": paths[0]})
        else:
            # ATTACH does not support bound paths; escape the SQL literal and validate the alias.
            literal = paths[0].replace("'", "''")
            connection.execute(f'ATTACH \'{literal}\' AS "{name}" (READ_ONLY)')
        if before != source_record(source, files, kind):
            raise ValueError(f"Source changed while loading: {source['path']}")
        records[name] = before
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
    if isinstance(value, list):
        return [json_value(item) for item in value]
    return value


def query_parameters(connection: duckdb.DuckDBPyConnection, sql: str) -> set:
    statements = connection.extract_statements(sql)
    if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
        raise ValueError("Each query must contain exactly one SELECT statement")
    return set(statements[0].named_parameters)


def query_rows(connection: duckdb.DuckDBPyConnection, sql: str, parameters: dict) -> tuple[list, list]:
    required = query_parameters(connection, sql)
    missing = required - parameters.keys()
    if missing:
        raise ValueError(f"Missing query parameters: {', '.join(sorted(missing))}")
    cursor = connection.execute(sql, {key: parameters[key] for key in required})
    # shortcut: results fit in memory, use streaming exports for reports above 100,000 rows.
    return checked_rows([column[0] for column in cursor.description], cursor.fetchmany(MAX_ROWS + 1))


def checked_rows(columns: list, rows: list) -> tuple[list, list]:
    """Name each row's values and apply the limits every query has, whoever ran it."""
    if len(set(columns)) != len(columns):
        raise ValueError("Query columns must have unique names; add SQL aliases")
    if len(rows) > MAX_ROWS:
        raise ValueError(f"Report query exceeds {MAX_ROWS:,} rows; aggregate or filter it in SQL")
    return columns, [dict(zip(columns, map(json_value, row), strict=True)) for row in rows]


@dataclass(frozen=True)
class Typeface:
    """A bundled font: the family name its files declare, and the CSS font-feature-settings it is set with."""
    family: str
    woff2: Path
    # The static chart renderer reads fonts from this file's folder; only the text face needs one.
    ttf: Path | None = None
    features: str = "normal"
    weights: str = "100 900"


@dataclass(frozen=True)
class Fonts:
    """The faces a report is set in: `text` for prose, tables and charts, `code` for code."""
    text: Typeface = Typeface("Inter Variable", ASSETS / "fonts/InterVariable.woff2",
                              ASSETS / "fonts/InterVariable.ttf", '"ss03", "cv11"')
    code: Typeface = Typeface("OpenMono", ASSETS / "fonts/OpenMono-Regular.woff2", weights="400")

    def __post_init__(self) -> None:
        if self.text.ttf is None:
            raise ValueError(f"The text font {self.text.family!r} needs a TTF file, which draws the static charts")

    def css(self) -> str:
        """The faces with their files inline, and the variables report.css sets text with."""
        faces = "".join(
            f'@font-face {{ font-family: "{face.family}"; src: url("data:font/woff2;base64,'
            f'{base64.b64encode(face.woff2.read_bytes()).decode("ascii")}") format("woff2"); '
            f'font-style: normal; font-weight: {face.weights}; font-display: swap; }}\n'
            for face in (self.text, self.code))
        return (f'{faces}:root {{ --body: "{self.text.family}", system-ui, -apple-system, sans-serif; '
                f'--body-features: {self.text.features}; '
                f'--mono: "{self.code.family}", ui-monospace, monospace; }}\n')


FONTS = Fonts()


def theme(*, dark: bool, font: str = Fonts.text.family) -> dict:
    """Shared chart typography, colours, and geometry, matching the report's paper and type."""
    ink = "#ededee" if dark else "#171717"
    muted = "#a2a2a6" if dark else "#6b6b6b"
    # Axis labels stay at 4.5:1 contrast or better against the chart background.
    faint = "#8e8e94" if dark else "#737373"
    grid = "#26262a" if dark else "#f0f0f1"
    return {
        "background": "#161618" if dark else "#ffffff", "font": font, "padding": 4,
        "view": {"stroke": None},
        # A single series has no colour encoding; it takes the first palette colour here.
        "mark": {"color": (DARK_PALETTE if dark else PALETTE)[0]},
        "title": {"anchor": "start", "fontSize": 14, "fontWeight": 600, "color": ink, "offset": 16,
                  "subtitleFontSize": 12, "subtitleColor": muted, "subtitlePadding": 4},
        "axis": {"labelColor": faint, "labelFontSize": 11, "titleColor": muted, "titleFontSize": 11,
                 "titleFontWeight": 400, "titlePadding": 10, "gridColor": grid, "domain": False,
                 "ticks": False, "labelPadding": 8},
        "axisX": {"grid": False},
        "axisBand": {"grid": False},
        "legend": {"orient": "top-right", "direction": "horizontal", "title": None, "labelFontSize": 11.5,
                   "labelColor": muted, "symbolType": "square", "symbolSize": 70, "columnPadding": 14,
                   "offset": 12},
        "header": {"labelColor": muted, "titleColor": muted},
        "range": {"category": DARK_PALETTE if dark else PALETTE,
                  # `highlight` charts: everything else recedes, the highlighted value takes the accent.
                  "highlight": ["#3a3a3f", DARK_PALETTE[0]] if dark else ["#cfcfd4", PALETTE[0]],
                  "highlight_text": [muted, ink]}, "line": {"strokeWidth": 2},
        "point": {"filled": True, "size": 42}, "bar": {"cornerRadiusEnd": 4},
        "scale": {"bandPaddingInner": 0.38, "bandPaddingOuter": 0.22, "offsetBandPaddingInner": 0.12},
        # Vega's black default vanishes in dark mode.
        "rule": {"color": muted}, "text": {"color": muted, "fontSize": 11.5},
        "style": {"errorbar": {"color": ink}},
    }


def deep_merge(base: dict, override: dict) -> dict:
    merged = dict(base)
    for key, value in override.items():
        merged[key] = deep_merge(merged[key], value) if isinstance(value, dict) and isinstance(
            merged.get(key), dict) else value
    return merged


def vega_lite_spec(settings: dict, rows: list) -> dict:
    """Wrap an authored Vega-Lite spec with the query's rows; the theme is applied by `themed`."""
    spec = copy.deepcopy(mapping(settings["vega_lite"], "vega_lite"))
    mixed = BUILT_IN_CHART_FIELDS & settings.keys()
    if mixed:
        raise ValueError(f"vega_lite charts define their own encoding; remove {', '.join(sorted(mixed))}")

    def check(node: object, top: bool) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in {"data", "datasets"} and not top:
                    raise ValueError("vega_lite specs cannot declare data; the chart's query supplies it")
                if key == "url":
                    raise ValueError("vega_lite specs cannot load URLs; reports must stay self-contained")
                if key == "mark" and "image" in (value, value.get("type") if isinstance(value, dict) else None):
                    raise ValueError("vega_lite specs cannot use image marks; they load files when viewed")
                check(value, False)
        elif isinstance(node, list):
            for item in node:
                check(item, False)

    if {"data", "datasets"} & spec.keys():
        raise ValueError("vega_lite specs cannot declare data; the chart's query supplies it")
    check(spec, True)
    spec["data"] = {"values": rows}
    if not is_composite(spec):
        spec.setdefault("width", 720)
        spec.setdefault("height", 300)
    spec.setdefault("$schema", f"https://vega.github.io/schema/vega-lite/v{VEGA_LITE.split('.')[0]}.json")
    return spec


def is_composite(spec: dict) -> bool:
    """Concats, facets and repeats, including a unit spec faceted by a row or column encoding."""
    encoding = spec.get("encoding")
    return bool(COMPOSITE_CHART_KEYS & spec.keys()) or (
        isinstance(encoding, dict) and bool(FACET_ENCODINGS & encoding.keys()))


def themed(spec: dict, *, dark: bool, font: str = Fonts.text.family) -> dict:
    """Apply the report theme under any config the spec sets itself."""
    return spec | {"config": deep_merge(theme(dark=dark, font=font), spec.get("config", {}))}


def chart_spec(settings: dict, columns: list, rows: list, *, dark: bool = False) -> dict:
    """The complete, themed Vega-Lite spec for a chart, with its rows inline."""
    return themed(chart_body(settings, columns, rows), dark=dark)


def named_ranges(node: object) -> object:
    """Swap ["@name"] placeholders for theme range names, which Altair's validation does not know."""
    if isinstance(node, dict):
        return {key: named_ranges(value) for key, value in node.items()}
    if isinstance(node, list):
        if len(node) == 1 and isinstance(node[0], str) and node[0].startswith("@"):
            return node[0][1:]
        return [named_ranges(item) for item in node]
    return node


def chart_body(settings: dict, columns: list, rows: list) -> dict:
    """A chart's Vega-Lite spec with its rows inline and no theme."""
    if "vega_lite" in settings:
        return vega_lite_spec(settings, rows)
    kind = settings.get("type", "line")
    if kind not in {"line", "bar", "point"}:
        raise ValueError(f"Unsupported chart type: {kind}; use line, bar or point, or vega_lite")
    for required in ("x", "y"):
        if required not in settings:
            raise ValueError(f"Missing required field {required}")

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
    x_axis = {"labelAngle": 0, "labelOverlap": True}
    if "x_format" in settings:
        dates = [row[x] for row in rows if row[x] is not None]
        if xt != "temporal" and dates and all(isinstance(value, str) and ISO_DATE.match(value) for value in dates):
            # Dates on an ordinal axis arrive as ISO text; format them as UTC so labels never shift a day.
            x_axis["labelExpr"] = f"utcFormat(toDate(datum.value), {json.dumps(settings['x_format'])})"
        else:
            x_axis["format"] = settings["x_format"]
    encoding = {
        "x": alt.X(field=x, type=xt, title=settings.get("x_label", x), axis=alt.Axis(**x_axis)),
        "y": alt.Y(field=y, type=yt, title=settings.get("y_label", y),
                   axis=alt.Axis(format=settings.get("y_format", ",.2~f"))),
        "tooltip": tooltip,
    }
    if "series" in settings:
        series, st = field(settings["series"], "nominal")
        domain = sorted({row[series] for row in rows if row[series] is not None}, key=str)
        encoding["color"] = alt.Color(field=series, type=st, scale=alt.Scale(domain=domain))
        if kind == "bar" and series != x:
            encoding["xOffset"] = alt.XOffset(field=series, type=st)

    highlighted = None
    if "highlight" in settings:
        if "series" in settings:
            raise ValueError("highlight colours one x value against the rest, so it cannot be combined with series")
        target = settings["highlight"]
        if target == "last":
            target = next((row[x] for row in reversed(rows) if row[x] is not None), None)
        target = json_value(target)
        highlighted = f"datum[{json.dumps(x)}] === {json.dumps(target)} ? 'current' : 'other'"
        encoding["color"] = alt.Color(field="highlighted", type="nominal", legend=None,
                                      scale=alt.Scale(domain=["other", "current"], range=["@highlight"]))
        chart = chart.transform_calculate(highlighted=highlighted)

    chart = chart.encode(**encoding)
    if "y_lower" in settings or "y_upper" in settings:
        if "y_lower" not in settings or "y_upper" not in settings or yt != "quantitative":
            raise ValueError("Error bars require y_lower, y_upper, and a quantitative y field")
        lower, lower_type = field(settings["y_lower"], "quantitative")
        upper, upper_type = field(settings["y_upper"], "quantitative")
        if lower_type != "quantitative" or upper_type != "quantitative":
            raise ValueError("Error-bar bounds must be quantitative")
        for row in rows:
            low, high = row[lower], row[upper]
            if low is None and high is None:
                continue
            if (not isinstance(low, (int, float)) or not isinstance(high, (int, float))
                    or not math.isfinite(low) or not math.isfinite(high) or low > high):
                raise ValueError("Error-bar bounds must be finite, ordered numbers or both null")
        bars = alt.Chart(alt.Data(values=rows)).encode(**{
            key: value for key, value in encoding.items() if key != "color"
        })
        rule = bars.mark_rule(strokeWidth=1.4, style="errorbar").encode(
            y=alt.Y(field=lower, type="quantitative", title=settings.get("y_label", y)),
            y2=alt.Y2(field=upper))
        ticks = bars.mark_tick(orient="horizontal", size=9, thickness=1.4, style="errorbar")
        low_tick = ticks.encode(y=alt.Y(field=lower, type="quantitative"))
        high_tick = ticks.encode(y=alt.Y(field=upper, type="quantitative"))
        chart = alt.layer(chart, rule, low_tick, high_tick)
    if settings.get("labels"):
        text = alt.Chart(alt.Data(values=rows)).mark_text(baseline="bottom", dy=-6, fontWeight=500)
        label_encoding = {key: value for key, value in encoding.items() if key in {"x", "y", "xOffset"}}
        label_encoding["text"] = alt.Text(field=y, type="quantitative",
                                          format=settings.get("label_format", settings.get("y_format", ",.2~f")))
        if highlighted:
            text = text.transform_calculate(highlighted=highlighted)
            label_encoding["color"] = alt.Color(field="highlighted", type="nominal", legend=None,
                                                scale=alt.Scale(domain=["other", "current"], range=["@highlight_text"]))
        chart = alt.layer(chart, text.encode(**label_encoding))
        if highlighted:
            # Bars and labels use different highlight ranges, so their colour scales stay separate.
            chart = chart.resolve_scale(color="independent")
    # A chart with a headline above it needs no title of its own unless one is set.
    title = settings.get("title", None if "headline" in settings else y)
    properties = {"width": 720, "height": 300}
    if title is not None:
        properties["title"] = alt.TitleParams(title, subtitle=settings.get("subtitle", ""))
    spec = named_ranges(chart.properties(**properties).to_dict())
    # Altair may hoist rows into named datasets; keep one inline copy that render() can swap for a reference.
    spec.pop("datasets", None)
    spec["data"] = {"values": rows}
    return spec


def table_settings(name: str, tables: dict, queries: dict) -> tuple[str, dict, int | None]:
    """Return the query, column settings and row limit for a `{{ table:name }}` reference."""
    if name in tables:
        settings = mapping(tables[name], f"Table {name}")
        unknown = settings.keys() - {"query", "columns", "limit"}
        if unknown:
            raise ValueError(f"Table {name}: unknown fields {', '.join(sorted(unknown))}; "
                             "use query, columns and limit")
        limit = settings.get("limit")
        if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool) or limit < 1):
            raise ValueError(f"Table {name}: limit must be a positive whole number of rows")
        query = settings.get("query", name)
        if query not in queries:
            raise ValueError(f"Table {name}: unknown query {query}")
        if name in queries and query != name:
            raise ValueError(f"Table {name} shares its name with a different query; rename one of them")
        columns = {}
        for column, value in mapping(settings.get("columns", {}), f"Table {name}: columns").items():
            if isinstance(value, str):
                value = {"format": value}
            value = mapping(value, f"Table {name}: columns.{column}")
            unknown = value.keys() - COLUMN_SETTINGS
            if unknown:
                raise ValueError(f"Table {name}: columns.{column} has unknown fields {', '.join(sorted(unknown))}")
            bar = value.get("bar", False)
            if not (isinstance(bar, bool) or (isinstance(bar, (int, float)) and bar > 0)):
                raise ValueError(f"Table {name}: columns.{column}.bar must be true or a positive maximum")
            if value.get("delta", "higher") not in {"higher", "lower", "neither"}:
                raise ValueError(f"Table {name}: columns.{column}.delta must be higher, lower or neither")
            for key in ("warn_below", "warn_above"):
                if key in value and (isinstance(value[key], bool) or not isinstance(value[key], (int, float))):
                    raise ValueError(f"Table {name}: columns.{column}.{key} must be a number")
            columns[str(column)] = value
        return query, columns, limit
    if name in queries:
        return name, {}, None
    raise ValueError(f"Unknown table reference: {name}")


def cell_text(value: object, spec: str | None, label: str) -> str:
    """Display text for a value. Negative numbers get a true minus sign; downloads keep raw values."""
    text = formatted(value, spec, label)
    if is_number(value) and value < 0:
        text = re.sub(r"^([^\d-]*)-", "\\1\u2212", text, count=1)
    return text


def formatted(value: object, spec: str | None, label: str) -> str:
    if value is None:
        return "—"
    if spec is not None:
        if isinstance(value, str) and re.search(r"%[a-zA-Z]", spec):
            # Query dates arrive as ISO text; strftime formats such as `%d %b %Y` apply to the date.
            try:
                value = datetime.fromisoformat(value)
            except ValueError:
                pass
        try:
            # A spec with braces is a template with literal text, such as `{:+.1f} pts`.
            return spec.format(value) if "{" in spec else format(value, spec)
        except (TypeError, ValueError, IndexError, KeyError) as error:
            raise ValueError(f"{label}: format {spec!r} cannot apply to {value!r}") from error
    if isinstance(value, float):
        # Shortest stable form: 0.1 + 0.2 shows as 0.3; whole floats keep a decimal point.
        text = format(value, ".15g")
        return text + ".0" if text.lstrip("-").isdigit() else text
    return str(value)


COLUMN_SETTINGS = {"format", "label", "bar", "warn_below", "warn_above", "delta"}


def is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def table_html(columns: list, rows: list, settings: dict | None = None, name: str = "table",
               limit: int | None = None) -> str:
    settings = settings or {}
    total = len(rows)
    rows = rows[:limit]
    unknown = settings.keys() - set(columns)
    if unknown:
        raise ValueError(f"Table {name}: unknown columns {', '.join(sorted(unknown))}")
    numeric = {column for column in columns
               if any(row[column] is not None for row in rows)
               and all(row[column] is None or (isinstance(row[column], (int, float))
                                               and not isinstance(row[column], bool)) for row in rows)}

    texts = {column: [cell_text(row[column], settings.get(column, {}).get("format"),
                                f"Table {name} column {column}") for row in rows] for column in columns}
    # Long text wraps; identifiers, dates and numbers stay on one line and the table scrolls instead.
    wrapping = {column for column in columns if column not in numeric
                and any(len(text) > WRAP_CELL_CHARACTERS for text in texts[column])}

    def attributes(column: str) -> str:
        return " class='num'" if column in numeric else ""

    head = "".join(f"<th scope='col'{attributes(column)}>"
                   f"{html.escape(str(settings.get(column, {}).get('label', column)))}</th>" for column in columns)
    # Bars scale to a fixed maximum, or to the largest value shown.
    scale = {}
    for column, options in settings.items():
        if options.get("bar"):
            values = [abs(row[column]) for row in rows if is_number(row[column])]
            scale[column] = options["bar"] if options["bar"] is not True else max(values, default=0) or 1

    def cell(index: int, row: dict, column: str) -> str:
        options = settings.get(column, {})
        value = row[column]
        text = html.escape(texts[column][index])
        classes = ["num"] if column in numeric else ["wrap"] if column in wrapping else []
        if is_number(value) and (("warn_below" in options and value < options["warn_below"])
                                 or ("warn_above" in options and value > options["warn_above"])):
            classes.append("warn-cell")
        if "delta" in options and is_number(value):
            better = options["delta"]
            tone = "" if value == 0 or better == "neither" else (
                " good" if (value > 0) == (better == "higher") else " bad")
            text = f'<span class="delta{tone}">{text}</span>'
        if column in scale and is_number(value):
            width = max(0.0, min(100.0, abs(value) / scale[column] * 100))
            classes.append("bar-cell")
            text = (f'<span class="cell-bar"><span style="width:{width:.1f}%"></span></span>'
                    f'<span class="cell-value">{text}</span>')
        attribute = f" class='{' '.join(classes)}'" if classes else ""
        return f"<td{attribute}>{text}</td>"

    body = "".join("<tr>" + "".join(cell(index, row, column) for column in columns) + "</tr>"
                   for index, row in enumerate(rows))
    note = ""
    if len(rows) < total:
        note = (f'<p class="table-note">Showing the first {len(rows):,} of {total:,} rows. '
                "The CSV download under Query and data has every row.</p>")
    return f'<div class="wide"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>{note}'


def download(name: str, mime: str, data: bytes, label: str, element_id: str | None = None) -> str:
    if mime.startswith(("text/", "application/json")):
        # Percent-encoding keeps CSV, JSON and Markdown close to their raw size; base64 adds a third.
        href = f"data:{mime};charset=utf-8,{urllib.parse.quote(data, safe=URL_SAFE)}"
    else:
        href = f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
    identity = f'id="{element_id}" ' if element_id else ""
    return (f'<a {identity}href="{href}" download="{html.escape(name, quote=True)}">'
            f'{html.escape(label)}</a>')


def workings(sql: str, link: str) -> str:
    return (f'<details class="workings"><summary>Query and data</summary>'
            f'<pre><code>{html.escape(sql)}</code></pre>'
            f'{link}</details>')


# Classes authors may set with `[text]{.chip .good}`; anything else is a typo or not a style.
SPAN_CLASSES = {"chip", "good", "warn", "bad", "info", "muted"}
CALLOUT_KINDS = ("info", "good", "warn", "bad")
CALLOUT_ICONS = {
    "info": '<circle cx="8" cy="8" r="6.25"/><path d="M8 7.25v3.5M8 5.2v.05"/>',
    "good": '<circle cx="8" cy="8" r="6.25"/><path d="m5.5 8.2 1.8 1.8 3.3-3.6"/>',
    "warn": '<circle cx="8" cy="8" r="6.25"/><path d="M8 4.9v3.6M8 10.8v.05"/>',
    "bad": '<circle cx="8" cy="8" r="6.25"/><path d="m5.9 5.9 4.2 4.2M10.1 5.9l-4.2 4.2"/>',
}


def callout_parts(info: str) -> tuple[str, str]:
    """`callout warn At risk` → ("warn", "At risk"); the kind defaults to info."""
    words = info.strip().split(None, 1)
    rest = words[1] if len(words) > 1 else ""
    first, _, title = rest.partition(" ")
    return (first, title.strip()) if first in CALLOUT_KINDS else ("info", rest.strip())


def render_container(renderer, tokens: list, index: int, options, env) -> str:
    token = tokens[index]
    name = token.type.removeprefix("container_").rsplit("_", 1)[0]
    if token.nesting == -1:
        return "</aside>\n" if name == "callout" else "</div>\n"
    if name == "callout":
        kind, title = callout_parts(token.info)
        heading = ""
        if title:
            icon = (f'<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" '
                    f'stroke-width="1.5" stroke-linecap="round" aria-hidden="true">{CALLOUT_ICONS[kind]}</svg>')
            heading = f'<p class="callout-title">{icon}<span>{html.escape(title)}</span></p>'
        return f'<aside class="callout {kind}">{heading}\n'
    return f'<div class="{name}">\n'


def checked_spans(state) -> None:
    """Allow only the documented style classes on `[text]{...}` spans."""
    for token in state.tokens:
        for child in token.children or []:
            if child.type != "span_open":
                continue
            classes = str(child.attrs.get("class", "")).split()
            unknown = [name for name in classes if name not in SPAN_CLASSES]
            if unknown or not classes:
                raise ValueError(f"Unknown span style {' '.join('.' + name for name in unknown) or '{}'} in "
                                 f"{token.content!r}; use {', '.join('.' + name for name in sorted(SPAN_CLASSES))}")


def report_markdown() -> MarkdownIt:
    """CommonMark with tables, `::: callout`/`cards`/`card` blocks and `[text]{.chip}` spans; raw HTML stays off."""
    markdown = MarkdownIt("commonmark", {"html": False}).enable("table")
    markdown.use(attrs_plugin, after=(), spans=True, allowed=("class",))
    for name in ("callout", "cards", "card"):
        markdown.use(container_plugin, name=name, render=render_container)
    markdown.core.ruler.push("querymd_spans", checked_spans)
    return markdown


def header_texts(config: dict) -> list:
    """The eyebrow and tag texts, which may hold inline references."""
    texts = [config["eyebrow"]] if isinstance(config.get("eyebrow"), str) else []
    for tag in config.get("tags", []) or []:
        text = tag.get("text") if isinstance(tag, dict) else tag
        if isinstance(text, str):
            texts.append(text)
    return texts


def resolved_text(text: str, plan: "Plan", results: "Results") -> str:
    return html.escape(INLINE.sub(lambda match: inline_text(match, plan, results), text))


def decorate_header(tokens: list, plan: "Plan", results: "Results") -> list:
    """Put the eyebrow above the first `#` heading, tags below it, and mark the next paragraph as the lead."""
    config = plan.config
    eyebrow = (f'<p class="eyebrow">{resolved_text(config["eyebrow"], plan, results)}</p>\n'
               if config.get("eyebrow") else "")
    chips = []
    for tag in config.get("tags", []) or []:
        text, status = (tag.get("text", ""), tag.get("status")) if isinstance(tag, dict) else (tag, None)
        chips.append(f'<span class="chip{" " + status if status else ""}">{resolved_text(text, plan, results)}</span>')
    tags = f'<p class="tags">{"".join(chips)}</p>\n' if chips else ""
    block = Token("html_block", "", 0)
    title = next((index for index, token in enumerate(tokens)
                  if token.type == "heading_open" and token.tag == "h1"), None)
    if title is None:
        block.content = eyebrow + tags
        return [block, *tokens] if block.content else tokens
    close = next(index for index in range(title, len(tokens)) if tokens[index].type == "heading_close")
    tokens = list(tokens)
    if close + 1 < len(tokens) and tokens[close + 1].type == "paragraph_open":
        lead = copy.copy(tokens[close + 1])
        lead.attrs = dict(lead.attrs) | {"class": "lead"}
        tokens[close + 1] = lead
    after = Token("html_block", "", 0)
    after.content = tags
    block.content = eyebrow
    return [*tokens[:title], *([block] if eyebrow else []), *tokens[title:close + 1],
            *([after] if tags else []), *tokens[close + 1:]]


def references(tokens: list) -> list:
    """Find `{{ chart:name }}` and `{{ table:name }}` paragraphs, leaving code literal."""
    found = []
    for index, token in enumerate(tokens):
        match = REFERENCE.fullmatch(token.content.strip()) if token.type == "inline" else None
        if match and tokens[index - 1].type == "paragraph_open":
            found.append((index, *match.groups()))
    return found


def inline_references(tokens: list) -> list:
    """Find `{{ value:query.column }}` and `{{ param:name }}` in text, leaving code literal."""
    found = []
    for token in tokens:
        if token.type == "container_callout_open":
            found.extend(INLINE.finditer(token.info))
        if token.type != "inline":
            continue
        for child in token.children or []:
            if child.type == "text":
                found.extend(INLINE.finditer(child.content))
    return found


def inline_text(match: re.Match, plan: "Plan", results: "Results") -> str:
    """The formatted text for one inline reference."""
    kind, name, column, spec = match.groups()
    spec = spec or None
    if kind == "param":
        value = plan.parameters[name]
        label = f"Parameter {name}"
        if isinstance(value, list):
            return ", ".join(cell_text(item, spec, label) for item in value)
        return cell_text(value, spec, label)
    columns, rows = results.rows[name]
    label = f"Value {name}.{column}"
    if column not in columns:
        raise ValueError(f"{label}: query {name} has no column {column}; it returns {', '.join(columns)}")
    if len(rows) != 1:
        raise ValueError(f"{label}: query {name} returns {len(rows):,} rows; "
                         "inline values need a query that returns exactly one row")
    return cell_text(rows[0][column], spec, label)


def substitute_inline(tokens: list, plan: "Plan", results: "Results") -> list:
    """Copies of the tokens with inline references replaced by their formatted values."""
    replaced = []
    for token in tokens:
        if token.type == "container_callout_open" and INLINE.search(token.info):
            token = copy.copy(token)
            token.info = INLINE.sub(lambda match: inline_text(match, plan, results), token.info)
        if token.type == "inline" and token.children and any(
                child.type == "text" and INLINE.search(child.content) for child in token.children):
            token = copy.copy(token)
            token.children = [copy.copy(child) for child in token.children]
            for child in token.children:
                if child.type == "text":
                    child.content = INLINE.sub(lambda match: inline_text(match, plan, results), child.content)
        replaced.append(token)
    return replaced


def single_value(reference: str, results: "Results", label: str) -> object:
    """The value of `query.column` from a query that returns exactly one row."""
    name, _, column = reference.partition(".")
    columns, rows = results.rows[name]
    if column not in columns:
        raise ValueError(f"{label}: query {name} has no column {column}; it returns {', '.join(columns)}")
    if len(rows) != 1:
        raise ValueError(f"{label}: query {name} returns {len(rows):,} rows; "
                         "single values need a query that returns exactly one row")
    return rows[0][column]


def column_values(reference: str, results: "Results", label: str) -> list:
    """Every value of `query.column`, in query order."""
    name, _, column = reference.partition(".")
    columns, rows = results.rows[name]
    if column not in columns:
        raise ValueError(f"{label}: query {name} has no column {column}; it returns {', '.join(columns)}")
    return [row[column] for row in rows]


def checked_reference(reference: object, queries: dict, label: str) -> None:
    if not isinstance(reference, str) or "." not in reference:
        raise ValueError(f"{label} must name a query column as query.column, not {reference!r}")
    if reference.partition(".")[0] not in queries:
        raise ValueError(f"{label}: unknown query {reference.partition('.')[0]}")


def checked_stat(item: object, queries: dict, label: str) -> None:
    mapping(item, label)
    checked_reference(item.get("value"), queries, f"{label} value")
    for key in ("delta", "trend"):
        if key in item:
            checked_reference(item[key], queries, f"{label} {key}")
    if item.get("better", "higher") not in {"higher", "lower", "neither"}:
        raise ValueError(f"{label}: better must be higher, lower or neither")


def stat_items(name: str, stats: dict, queries: dict) -> list:
    """Validated items of one `stats` strip."""
    items = stats.get(name)
    if not isinstance(items, list) or not items:
        raise ValueError(f"Stats {name} must be a non-empty list of items")
    for position, item in enumerate(items):
        checked_stat(item, queries, f"Stats {name} item {position + 1}")
    return items


def sparkline(values: list) -> str:
    """Mini bars of the last twelve values; the latest is highlighted."""
    numbers = [value for value in values if isinstance(value, (int, float)) and not isinstance(value, bool)][-12:]
    if len(numbers) < 2:
        return ""
    low, high = min(0, *numbers), max(numbers)
    span = (high - low) or 1
    width, gap, height = 4, 2, 22
    bars = "".join(
        f'<rect x="{index * (width + gap)}" y="{height - max(2, (value - low) / span * height):.1f}" '
        f'width="{width}" height="{max(2, (value - low) / span * height):.1f}" rx="1" '
        f'class="{"spark-now" if index == len(numbers) - 1 else "spark-bar"}"/>'
        for index, value in enumerate(numbers))
    return (f'<svg class="spark" width="{len(numbers) * (width + gap) - gap}" height="{height}" '
            f'aria-hidden="true">{bars}</svg>')


def stat_parts(item: dict, label: str, plan: "Plan", results: "Results") -> tuple[str, str, str]:
    """The title, value text and delta row of one stat or chart headline, as HTML."""
    value = html.escape(cell_text(single_value(item["value"], results, label), item.get("format"), label))
    pill = ""
    if "delta" in item:
        change = single_value(item["delta"], results, f"{label} delta")
        better = item.get("better", "higher")
        if is_number(change) and change != 0:
            rising = change > 0
            tone = "" if better == "neither" else " good" if rising == (better == "higher") else " bad"
            text = cell_text(abs(change), item.get("delta_format", item.get("format")), f"{label} delta")
            pill = f'<span class="delta{tone}">{"↑" if rising else "↓"} {html.escape(text)}</span>'
        elif change == 0:
            pill = '<span class="delta">No change</span>'
    compare = (f'<span class="compare">{resolved_text(item["compare"], plan, results)}</span>'
               if item.get("compare") else "")
    delta = f'<div class="stat-delta">{pill}{compare}</div>' if pill or compare else ""
    return resolved_text(str(item.get("label", "")), plan, results), value, delta


def stats_html(name: str, plan: "Plan", results: "Results") -> str:
    cells = []
    for position, item in enumerate(stat_items(name, plan.stats, plan.queries)):
        label = f"Stats {name} item {position + 1}"
        title, value, delta = stat_parts(item, label, plan, results)
        spark = sparkline(column_values(item["trend"], results, f"{label} trend")) if "trend" in item else ""
        cells.append(f'<div class="stat"><div class="stat-label">{title}</div><div class="stat-value">'
                     f'<span>{value}</span>{spark}</div>{delta}</div>')
    return f'<div class="stats">{"".join(cells)}</div>'


def headline_html(name: str, plan: "Plan", results: "Results") -> str:
    """The number above a chart, such as `This week 1,910 ↑ 41% since 1 Mar`."""
    item = plan.charts[name].get("headline")
    if not item:
        return ""
    title, value, delta = stat_parts(item, f"Chart {name} headline", plan, results)
    delta = delta.replace('class="stat-delta"', 'class="headline-delta"')
    return (f'<div class="chart-headline"><div class="stat-label">{title}</div>'
            f'<div class="headline-row"><span class="headline-value">{value}</span>{delta}</div></div>')


@dataclass
class Answer:
    """What a Runner returns for one query: values in column order, and the parameters the SQL used."""
    columns: list
    rows: list
    parameters: set


class Runner(Protocol):
    """Runs a report's queries somewhere other than QueryMD's own DuckDB."""

    def run(self, name: str, sql: str, parameters: dict) -> Answer:
        """Run one query. An error should be a ValueError that says what to change."""

    def sources(self) -> dict:
        """Describe what the queries read, for the report's provenance. Called after every query has run."""


@dataclass
class Plan:
    """A resolved report: composed definitions, effective parameters and parsed Markdown."""
    path: Path
    text: str
    body: str
    config: dict
    definitions: list
    local: dict
    parameters: dict
    markdown: MarkdownIt
    tokens: list
    found: list
    inline: list
    root: Path | None = None

    @property
    def queries(self) -> dict:
        return self.config["queries"]

    @property
    def charts(self) -> dict:
        return self.config.get("charts", {})

    @property
    def tables(self) -> dict:
        return self.config.get("tables", {})

    @property
    def stats(self) -> dict:
        return self.config.get("stats", {})

    @property
    def referenced(self) -> set:
        return {(kind, name) for _, kind, name in self.found}

    def referenced_charts(self) -> list:
        return sorted({name for kind, name in self.referenced if kind == "chart"})


@dataclass
class Results:
    """Query results and input fingerprints from one consistent read of the sources."""
    sources: dict
    rows: dict
    used_parameters: set
    evidence: list


def resolve(report: Path, overrides: dict, *, text: str | None = None, root: Path | None = None) -> Plan:
    """Parse and compose the report, bind parameters and check every reference.

    Pass text to use a draft in place of the file's contents; report then only says where relative
    paths start, and need not exist. Pass root to refuse includes and evidence outside that directory.
    """
    report = report.resolve(strict=text is None)
    root = root.resolve(strict=True) if root is not None else None
    if text is None:
        text = report.read_text(encoding="utf-8")
    config, body = parse_report(text)
    local = {key: set(config.get(key, {})) for key in DEFINITIONS}
    config, definitions = compose_report(config, report.parent, root)
    declared = config.get("parameters", {})
    unknown = overrides.keys() - declared.keys()
    if unknown:
        raise ValueError(f"Unknown report parameters: {', '.join(sorted(unknown))}")
    parameters = {}
    for name, default in declared.items():
        named(name)
        parameter_value(name, default, None)
        parameters[name] = parameter_value(name, overrides.get(name, default), default)
    markdown = report_markdown()
    tokens = markdown.parse(body)
    plan = Plan(report, text, body, config, definitions, local, parameters, markdown, tokens,
                references(tokens), inline_references(tokens) +
                [match for header in header_texts(config) for match in INLINE.finditer(header)],
                root)
    for match in plan.inline:
        kind, name, column, _ = match.groups()
        if kind == "param" and name not in parameters:
            raise ValueError(f"Unknown parameter reference: {match[0]}")
        if kind == "param" and column:
            raise ValueError(f"Parameter references take no column: {match[0]}")
        if kind == "value" and name not in config["queries"]:
            raise ValueError(f"Unknown query in value reference: {match[0]}")
        if kind == "value" and not column:
            raise ValueError(f"Value references need a column, as in {{{{ value:{name}.column }}}}: {match[0]}")
    for name, sql in plan.queries.items():
        named(name)
        if not isinstance(sql, str):
            raise ValueError(f"Query {name} must be a SQL string")
    for name in plan.tables:
        named(name)
        table_settings(name, plan.tables, plan.queries)
    for name, settings in plan.charts.items():
        named(name)
        settings = mapping(settings, f"Chart {name}")
        if "query" not in settings:
            raise ValueError(f"Chart {name}: missing required field query")
        if settings["query"] not in plan.queries:
            raise ValueError(f"Chart {name}: unknown query {settings['query']}")
        if "headline" in settings:
            checked_stat(settings["headline"], plan.queries, f"Chart {name} headline")
    for _, kind, name in plan.found:
        if kind == "chart" and name not in plan.charts:
            raise ValueError(f"Unknown chart reference: {name}")
        if kind == "table":
            table_settings(name, plan.tables, plan.queries)
        if kind == "stats" and name not in plan.stats:
            raise ValueError(f"Unknown stats reference: {name}")
    for name in plan.stats:
        named(name)
        stat_items(name, plan.stats, plan.queries)
    return plan


def execute(plan: Plan, runner: Runner | None = None) -> Results:
    """Run every query and fingerprint evidence.

    Without a runner, QueryMD loads the report's sources into DuckDB and reads them in one transaction.
    """
    if runner is None:
        sources, rows, used_parameters = execute_locally(plan)
    else:
        if plan.config["sources"]:
            raise ValueError("sources cannot be used here: this report's queries run on existing tables, "
                             "so remove sources and name the tables in the SQL")
        rows = {}
        used_parameters = set()
        for name, sql in plan.queries.items():
            try:
                answer = runner.run(name, sql, dict(plan.parameters))
                rows[name] = checked_rows(list(answer.columns), list(answer.rows))
            except ValueError as error:
                raise ValueError(f"Query {name}: {error}") from error
            used_parameters |= set(answer.parameters)
        sources = runner.sources()
    evidence = []
    for path in plan.config.get("evidence", []):
        path = (plan.path.parent / path).resolve(strict=True)
        evidence.append(fingerprint(path, hash_content=True) | {"path": shown(path, plan.root)})
    return Results(sources, rows, used_parameters, evidence)


def execute_locally(plan: Plan) -> tuple[dict, dict, set]:
    """Load the sources and run every query in one read-only transaction."""
    if not plan.config["sources"]:
        raise ValueError("sources must not be empty after including library definitions")
    rows = {}
    used_parameters = set()
    with duckdb.connect() as connection:
        sources = load_sources(connection, plan.config["sources"], plan.path.parent)
        connection.execute("BEGIN TRANSACTION")
        for name, sql in plan.queries.items():
            try:
                used_parameters |= query_parameters(connection, sql)
                rows[name] = query_rows(connection, sql, plan.parameters)
            except (duckdb.Error, ValueError) as error:
                raise ValueError(f"Query {name}: {error}") from error
        connection.execute("COMMIT")
    return sources, rows, used_parameters


def warn_unused(plan: Plan, results: Results) -> None:
    """Warn about charts, tables and parameters written in the report but never used."""
    for kind, key in (("chart", "charts"), ("table", "tables"), ("stats", "stats")):
        for name in sorted(plan.local[key] - {name for k, name in plan.referenced if k == kind}):
            warnings.warn(f"{kind.capitalize()} {name} is defined in the report but never referenced; "
                          f"add {{{{ {kind}:{name} }}}} or remove it", UnusedDefinitionWarning, stacklevel=3)
    mentioned = {match[2] for match in plan.inline if match[1] == "param"}
    for name in sorted(plan.local["parameters"] - results.used_parameters - mentioned):
        warnings.warn(f"Parameter {name} is defined in the report but neither a query (${name}) "
                      f"nor the text ({{{{ param:{name} }}}}) uses it",
                      UnusedDefinitionWarning, stacklevel=3)


def snapshot(plan: Plan, results: Results) -> tuple[dict, str]:
    record = {"sources": results.sources, "parameters": plan.parameters, "queries": plan.queries,
              "evidence": results.evidence, "definitions": plan.definitions}
    return record, hashlib.sha256(json.dumps(record, sort_keys=True, default=str).encode()).hexdigest()


def csv_bytes(columns: list, rows: list) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=columns)
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue().encode()


# vl-convert raises ValueError; Altair raises its own schema error for settings it cannot express.
CHART_ERRORS = (ValueError, alt.utils.schemapi.SchemaValidationError)


def chart_error(name: str, error: Exception) -> ValueError:
    if isinstance(error, alt.utils.schemapi.SchemaValidationError):
        # Altair's message runs to a page of schema detail; its first sentence names the problem.
        return ValueError(f"Chart {name}: {str(error).strip().splitlines()[0]}")
    # Drop vl-convert's JavaScript stack frames; keep the Vega-Lite message.
    message = " ".join(line.strip() for line in str(error).splitlines()
                       if line.strip() and not line.strip().startswith("at "))
    return ValueError(f"Chart {name}: {message}")


def built_at() -> str:
    """Build time, or SOURCE_DATE_EPOCH when set so identical inputs give identical bytes."""
    epoch = os.environ.get("SOURCE_DATE_EPOCH")
    if epoch:
        try:
            return datetime.fromtimestamp(int(epoch), UTC).isoformat()
        except ValueError:
            raise ValueError(f"SOURCE_DATE_EPOCH must be whole seconds since 1970, not {epoch!r}") from None
    return datetime.now(UTC).isoformat()


def renderer_digest() -> dict:
    """Hash every file that shapes the output: the renderer module and its assets."""
    package = Path(__file__).parent
    paths = [Path(__file__), *(path for path in sorted(ASSETS.rglob("*")) if path.is_file())]
    files = {path.relative_to(package).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}
    combined = "".join(f"{name}\0{digest}\n" for name, digest in sorted(files.items()))
    return {"sha256": hashlib.sha256(combined.encode()).hexdigest(), "files": files}


def render(plan: Plan, results: Results, fonts: Fonts = FONTS) -> str:
    """Assemble the standalone HTML page."""
    font = fonts.text.family
    renderer = renderer_digest()
    record, digest = snapshot(plan, results)
    built = built_at()
    # Each CSV is embedded once, in the Data menu; "Query and data" links trigger that download.
    csv_files = {name: download(f"{name}.csv", "text/csv", csv_bytes(*result), f"{name}.csv", f"data-{name}")
                 for name, result in results.rows.items()}
    csv_links = {name: f'<a href="#data-{name}" data-download="{name}">Download {name}.csv</a>'
                 for name in results.rows}
    chart_html = {}
    specs = {}
    datasets = {}
    if VEGA_LITE not in vl_convert.get_vegalite_versions():
        raise ValueError(f"Altair emits Vega-Lite {VEGA_LITE}, which this vl-convert-python cannot compile; "
                         "upgrade vl-convert-python or pin an older altair")
    vl_convert.register_font_directory(str(fonts.text.ttf.parent))
    # Only referenced charts are rendered; library charts a report does not use cost nothing.
    for name in plan.referenced_charts():
        settings = plan.charts[name]
        query = settings["query"]
        columns, rows = results.rows[query]
        try:
            body = chart_body(settings, columns, rows)
            # One light static image is the print and no-JavaScript fallback; the browser draws the rest.
            light = themed(body, dark=False, font=font)
            if len(rows) <= STATIC_SVG_ROWS:
                fallback = vl_convert.vegalite_to_svg(light, vl_version=VEGA_LITE)
            else:
                png = vl_convert.vegalite_to_png(light, vl_version=VEGA_LITE, scale=2)
                fallback = (f'<img src="data:image/png;base64,{base64.b64encode(png).decode("ascii")}" '
                            f'alt="{html.escape(str(body.get("title", name)), quote=True)}">')
        except CHART_ERRORS as error:
            raise chart_error(name, error) from error
        # Rows are stored once per query; charts reference them by name.
        specs[name] = body | {"data": {"name": query}}
        # Column-wise rows avoid repeating every field name in every row; report.js rebuilds them.
        datasets[query] = {"columns": columns, "values": [[row[column] for column in columns] for row in rows]}
        empty = '<p class="notice">No observations match this query.</p>' if not rows else ""
        exports = ('<span class="exports" hidden>Download <button type="button" data-export="png">PNG</button> · '
                   '<button type="button" data-export="svg">SVG</button></span>')
        chart_html[name] = (f'<figure>{headline_html(name, plan, results)}'
                            f'<div class="viz" data-chart="{name}">{fallback}</div>{empty}'
                            f'<figcaption>{exports}</figcaption></figure>' +
                            workings(plan.queries[query], csv_links[query]))
    tokens = substitute_inline(plan.tokens, plan, results)
    for index, kind, name in plan.found:
        if kind == "chart":
            replacement = chart_html[name]
        elif kind == "stats":
            replacement = stats_html(name, plan, results)
        else:
            query, columns, limit = table_settings(name, plan.tables, plan.queries)
            replacement = (table_html(*results.rows[query], columns, name, limit) +
                           workings(plan.queries[query], csv_links[query]))
        token = copy.copy(tokens[index])
        tokens[index] = token
        for neighbour in (index - 1, index + 1):
            tokens[neighbour] = copy.copy(tokens[neighbour])
            tokens[neighbour].hidden = True
        token.type, token.tag, token.content, token.children = "html_block", "", replacement, None
    tokens = decorate_header(tokens, plan, results)
    rendered = plan.markdown.renderer.render(tokens, plan.markdown.options, {})
    provenance = record | {
        "generator": "querymd-v1", "snapshot": digest,
        "built_at": built,
        "report_sha256": hashlib.sha256(plan.text.encode()).hexdigest(),
        "renderer_sha256": renderer["sha256"],
        "renderer_files": renderer["files"],
        "fonts": {face.family: hashlib.sha256(face.woff2.read_bytes()).hexdigest()
                  for face in (fonts.text, fonts.code)},
        "versions": {name: importlib.metadata.version(name) for name in
                     ["duckdb", "altair", "vl-convert-python", "PyYAML", "markdown-it-py"]},
    }
    provenance_link = download("provenance.json", "application/json",
                               json.dumps(provenance, indent=2, default=str).encode(), "Sources and parameters")
    definition_link = download("report.md", "text/markdown", plan.text.encode(), "Report definition")
    resolved = ({key: value for key, value in plan.config.items() if key not in {"include", "base_dir"}} |
                {"parameters": plan.parameters, "evidence": [item["path"] for item in results.evidence]})
    resolved_text = "```report\n" + yaml.safe_dump(resolved, sort_keys=False) + "```\n\n" + plan.body
    resolved_link = download("resolved-report.md", "text/markdown", resolved_text.encode(), "Resolved definition")
    css = fonts.css() + (ASSETS / "report.css").read_text(encoding="utf-8")
    data_links = "".join(csv_files.values())
    script = (ASSETS / "report.js").read_text(encoding="utf-8")

    def embedded(value: object) -> str:
        return json.dumps(value, separators=(",", ":")).replace("<", "\\u003c")

    title = html.escape(str(plan.config.get("title", plan.path.stem)))
    vega_script = ""
    if specs:
        bundle = vl_convert.javascript_bundle(vl_version=VEGA_LITE)
        if re.search(r"</script|<!--", bundle, re.I):
            # Cannot appear inline without ending the element early; base64 is the safe fallback.
            encoded = base64.b64encode(bundle.encode()).decode("ascii")
            vega_script = f'<script src="data:text/javascript;base64,{encoded}"></script>'
        else:
            vega_script = f"<script>{bundle}</script>"
    updated = datetime.fromisoformat(built)
    topbar = ('<header class="topbar"><div class="crumbs">'
              '<svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" '
              'aria-hidden="true"><path d="M4 1.5h5.5L13 5v9.5H4z"/><path d="M9 1.5V5.5h4"/></svg>'
              f'<span>{title}</span></div><div class="meta">'
              f'<span class="updated">Updated {updated.day} {updated:%b %Y}</span>'
              '<details class="menu"><summary>Data</summary><div class="menu-panel">'
              f'<div class="menu-label">Query results</div>{data_links}<hr>'
              f'<div class="menu-label">Provenance</div>{provenance_link}{definition_link}{resolved_link}'
              '</div></details></div></header>')
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'{GENERATOR}<meta name="querymd-snapshot" content="{digest[:12]}">'
            f'<title>{title}</title><style>{css}</style></head><body><main class="paper">'
            f'{topbar}<div class="content">{rendered}</div></main>'
            f'<script type="application/json" id="chart-specs">{embedded(specs)}</script>'
            f'<script type="application/json" id="chart-data">{embedded(datasets)}</script>'
            '<script type="application/json" id="chart-themes">'
            f'{embedded({"light": theme(dark=False, font=font), "dark": theme(dark=True, font=font)})}</script>'
            f'{vega_script}<script>{script}</script></body></html>')


def checked_output(output: Path, report: Path) -> Path:
    """Refuse to overwrite the report or any file this renderer did not generate."""
    output = output.resolve()
    if output.suffix.lower() != ".html" or output.is_dir() or output == report:
        raise ValueError("Output must be an HTML file separate from the report definition")
    if output.exists():
        with output.open(encoding="utf-8") as handle:
            head = handle.read(4096)
            if not any(marker in head for marker in GENERATOR_MARKERS):
                raise ValueError(f"Refusing to replace a file not generated by this renderer: {output}")
    return output


def build(report: Path, output: Path, overrides: dict) -> Path:
    output = checked_output(output, report.resolve(strict=True))
    plan = resolve(report, overrides)
    results = execute(plan)
    for record in [*results.sources.values(), *results.evidence]:
        if output in record_paths(record):
            raise ValueError("Output must not replace an input source or evidence file")
    warn_unused(plan, results)
    page = render(plan, results)
    output.parent.mkdir(parents=True, exist_ok=True)
    # Stage beside the output so the final rename is atomic; a failed build keeps the previous report.
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".report-") as temporary:
        staged = Path(temporary) / "report.html"
        staged.write_text(page, encoding="utf-8")
        staged.replace(output)
    return output


def compose(report: Path, overrides: dict | None = None, *, runner: Runner | None = None,
            text: str | None = None, root: Path | None = None, fonts: Fonts = FONTS) -> str:
    """Return the report as one HTML page, without writing a file. See resolve for text and root.

    `fonts` sets the page and its charts in other faces, such as those of the app that shows it.
    """
    plan = resolve(report, overrides or {}, text=text, root=root)
    results = execute(plan, runner)
    warn_unused(plan, results)
    return render(plan, results, fonts)


def check(report: Path, overrides: dict) -> dict:
    """Validate everything a build would, without writing anything.

    Unlike a build, every chart and table is checked, referenced or not, so library files can be
    tested through any report that includes them.
    """
    plan = resolve(report, overrides)
    results = execute(plan)
    warn_unused(plan, results)
    for name, settings in plan.charts.items():
        columns, rows = results.rows[settings["query"]]
        try:
            vl_convert.vegalite_to_vega(chart_spec(settings, columns, rows), vl_version=VEGA_LITE)
        except CHART_ERRORS as error:
            raise chart_error(name, error) from error
    for name in sorted(set(plan.tables) | {name for kind, name in plan.referenced if kind == "table"}):
        query, columns, limit = table_settings(name, plan.tables, plan.queries)
        table_html(*results.rows[query], columns, name, limit)
    for match in plan.inline:
        inline_text(match, plan, results)
    for name in plan.stats:
        stats_html(name, plan, results)
    for name in plan.charts:
        headline_html(name, plan, results)
    return {"queries": len(plan.queries), "rows": sum(len(rows) for _, rows in results.rows.values()),
            "charts": len(plan.charts), "tables": len(plan.tables), "references": len(plan.found),
            "values": len(plan.inline)}


BROWSERS = ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome",
            "microsoft-edge", "microsoft-edge-stable", "msedge"]
BROWSER_PATHS = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
]
# Paper sizes in inches, as the DevTools protocol takes them.
PAPER = {"a4": (8.27, 11.69), "letter": (8.5, 11.0)}


def find_browser() -> str:
    """Chrome, Chromium or Edge: QUERYMD_BROWSER if set, else the first one found."""
    configured = os.environ.get("QUERYMD_BROWSER")
    if configured:
        if not (shutil.which(configured) or Path(configured).is_file()):
            raise ValueError(f"QUERYMD_BROWSER is set to {configured!r}, which is not an executable")
        return shutil.which(configured) or configured
    for name in BROWSERS:
        if found := shutil.which(name):
            return found
    for path in BROWSER_PATHS:
        if Path(path).is_file():
            return path
    raise ValueError("PDF output needs Chrome, Chromium or Edge; install one or set QUERYMD_BROWSER to its path")


class DevTools:
    """A minimal Chrome DevTools Protocol client over --remote-debugging-pipe (POSIX only)."""

    def __init__(self, browser: str, profile: str, timeout: float):
        # Chrome reads commands from fd 3 and writes replies to fd 4.
        self.commands_read, self.commands_write = os.pipe()
        self.replies_read, self.replies_write = os.pipe()
        arguments = [browser, "--headless", "--remote-debugging-pipe", f"--user-data-dir={profile}",
                     "--no-first-run", "--no-default-browser-check", "--disable-gpu", "--disable-extensions",
                     "--disable-background-networking", "--mute-audio", "about:blank"]
        if os.geteuid() == 0:
            # Chrome's sandbox refuses to run as root, as in many containers.
            arguments.insert(1, "--no-sandbox")

        def descriptors() -> None:
            # Move both ends clear of 3 and 4 first, so one dup2 cannot overwrite the other.
            commands, replies = os.dup(self.commands_read), os.dup(self.replies_write)
            commands, replies = os.dup2(commands, 100), os.dup2(replies, 101)
            os.dup2(commands, 3)
            os.dup2(replies, 4)

        # pass_fds keeps 3 and 4 open: subprocess closes other descriptors after preexec_fn runs.
        self.process = subprocess.Popen(arguments, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=None if os.environ.get("QUERYMD_BROWSER_DEBUG")
                                        else subprocess.DEVNULL,
                                        pass_fds=(3, 4, self.commands_read, self.replies_write),
                                        preexec_fn=descriptors)
        os.close(self.commands_read)
        os.close(self.replies_write)
        self.deadline = time.monotonic() + timeout
        self.buffer = b""
        self.events = []
        self.next_id = 0

    def receive(self) -> dict:
        while b"\0" not in self.buffer:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("PDF output timed out waiting for the browser")
            ready, _, _ = select.select([self.replies_read], [], [], remaining)
            if ready:
                chunk = os.read(self.replies_read, 1 << 20)
                if not chunk:
                    raise ValueError("The browser exited before the PDF was ready")
                self.buffer += chunk
        message, self.buffer = self.buffer.split(b"\0", 1)
        return json.loads(message)

    def send(self, method: str, params: dict | None = None, session: str | None = None) -> dict:
        self.next_id += 1
        message = {"id": self.next_id, "method": method, "params": params or {}}
        if session:
            message["sessionId"] = session
        os.write(self.commands_write, json.dumps(message).encode() + b"\0")
        while True:
            reply = self.receive()
            if reply.get("id") == self.next_id:
                if "error" in reply:
                    raise ValueError(f"Browser refused {method}: {reply['error'].get('message')}")
                return reply.get("result", {})
            self.events.append(reply)

    def wait_for(self, method: str) -> None:
        while not any(event.get("method") == method for event in self.events):
            self.events.append(self.receive())

    def close(self) -> None:
        try:
            os.write(self.commands_write, json.dumps({"id": 0, "method": "Browser.close"}).encode() + b"\0")
        except OSError:
            pass
        for descriptor in (self.commands_write, self.replies_read):
            os.close(descriptor)
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()


def pdf_bytes(html_path: Path, paper: str, timeout: float) -> bytes:
    """Print a generated report with a headless browser, using its print styles."""
    if os.name != "posix":
        raise ValueError("PDF output currently needs Linux or macOS; print the HTML from a browser instead")
    width, height = PAPER[paper]
    with tempfile.TemporaryDirectory(prefix="querymd-browser-") as profile:
        browser = DevTools(find_browser(), profile, timeout)
        try:
            target = browser.send("Target.createTarget", {"url": "about:blank"})["targetId"]
            session = browser.send("Target.attachToTarget", {"targetId": target, "flatten": True})["sessionId"]
            browser.send("Page.enable", session=session)
            browser.send("Page.navigate", {"url": html_path.as_uri()}, session=session)
            browser.wait_for("Page.loadEventFired")
            details = browser.send("Runtime.evaluate", {
                "expression": "document.fonts.ready.then(() => [document.title, "
                              "document.querySelector('meta[name=querymd-snapshot]')?.content || ''])",
                "awaitPromise": True, "returnByValue": True}, session=session)["result"]["value"]
            title, snapshot = (html.escape(part) for part in details)
            style = "width:100%;font:8px sans-serif;color:#646464;padding:0 0.6in;display:flex;"
            footer = (f'<div style="{style}"><span style="flex:1">{title} · Snapshot {snapshot}</span>'
                      '<span>Page <span class="pageNumber"></span> of <span class="totalPages"></span></span></div>')
            result = browser.send("Page.printToPDF", {
                "paperWidth": width, "paperHeight": height, "printBackground": True,
                "marginTop": 0.6, "marginBottom": 0.75, "marginLeft": 0.6, "marginRight": 0.6,
                "displayHeaderFooter": True, "headerTemplate": "<span></span>", "footerTemplate": footer,
            }, session=session)
        finally:
            browser.close()
    return base64.b64decode(result["data"])


def write_pdf(html_path: Path, pdf: Path, *, paper: str = "a4", timeout: float = 120) -> Path:
    """Print a generated HTML report to PDF, replacing only PDFs a browser printed."""
    html_path = html_path.resolve(strict=True)
    pdf = pdf.resolve()
    if pdf.suffix.lower() != ".pdf" or pdf.is_dir() or pdf == html_path:
        raise ValueError("PDF output must be a .pdf file separate from the HTML report")
    if paper not in PAPER:
        raise ValueError(f"Paper must be one of {', '.join(PAPER)}")
    if pdf.exists():
        with pdf.open("rb") as handle:
            existing = handle.read()
        # Chrome and Edge both print through Skia; anything else may be someone's own document.
        if not existing.startswith(b"%PDF") or b"Skia/PDF" not in existing:
            raise ValueError(f"Refusing to replace a PDF not printed by this renderer: {pdf}")
    data = pdf_bytes(html_path, paper, timeout)
    pdf.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=pdf.parent, prefix=".report-") as temporary:
        staged = Path(temporary) / "report.pdf"
        staged.write_bytes(data)
        staged.replace(pdf)
    return pdf


def watched_files(report: Path, previous: set) -> set:
    """The report, its library files, sources and evidence; falls back to the last good set."""
    report = report.resolve()
    try:
        config, _ = parse_report(report.read_text(encoding="utf-8"))
        config, definitions = compose_report(config, report.parent)
    except (OSError, ValueError, yaml.YAMLError):
        return previous | {report}
    paths = {report} | {Path(item["path"]) for item in definitions}
    for source in config["sources"].values():
        if isinstance(source, dict) and isinstance(source.get("path"), str):
            hint = (report.parent / source["path"]) / "metadata" / "version-hint.text"
            if source.get("type") == "iceberg" and hint.is_file():
                # A new snapshot moves the hint, not the metadata file it pointed to.
                paths.add(hint.resolve())
            try:
                paths |= set(source_files(source, report.parent))
            except (OSError, ValueError):
                # A pattern with no matches yet, or a missing file: watch the literal path.
                paths.add((report.parent / source["path"]).resolve())
    paths |= {Path(path) for path in config.get("evidence", [])}
    return paths


def state(paths: set) -> dict:
    snapshot = {}
    for path in paths:
        try:
            stat = path.stat()
            snapshot[path] = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            snapshot[path] = None
    return snapshot


def overrides_from(assignments: list) -> dict:
    overrides = {}
    for assignment in assignments:
        if "=" not in assignment:
            raise ValueError("--param requires NAME=VALUE")
        name, value = assignment.split("=", 1)
        # Converted later to the declared parameter's type, so `series=no` stays the string "no".
        overrides[name] = value
    return overrides


def run_with_warnings(action, *, strict: bool, failure: str) -> bool:
    """Run a build or check, printing warnings; --strict turns unused definitions into errors."""
    errors = (OSError, ValueError, KeyError, TypeError, yaml.YAMLError, duckdb.Error, UnusedDefinitionWarning)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("error" if strict else "always", UnusedDefinitionWarning)
        try:
            action()
            ok = True
        except errors as error:
            print(f"{failure}: {error}", file=sys.stderr, flush=True)
            ok = False
    for warning in caught:
        if issubclass(warning.category, UnusedDefinitionWarning):
            print(f"Warning: {warning.message}", file=sys.stderr, flush=True)
    return ok


def common_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("report", type=Path)
    parser.add_argument("--param", action="append", default=[], metavar="NAME=VALUE",
                        help="override a declared parameter; list parameters take comma-separated values")
    parser.add_argument("--strict", action="store_true",
                        help="treat unused charts, tables and parameters in the report as errors")


def check_main(arguments: list) -> None:
    parser = argparse.ArgumentParser(
        prog="querymd check",
        description="Validate a report, its library files, queries, charts and tables without writing output.")
    common_arguments(parser)
    args = parser.parse_args(arguments)
    try:
        overrides = overrides_from(args.param)
    except ValueError as error:
        parser.exit(1, f"Check failed: {error}\n")
    summary = {}

    def action() -> None:
        summary.update(check(args.report, overrides))

    if not run_with_warnings(action, strict=args.strict, failure="Check failed"):
        sys.exit(1)
    print(f"OK: {summary['queries']} queries ({summary['rows']:,} rows), {summary['charts']} charts, "
          f"{summary['tables']} tables, {summary['references']} references, {summary['values']} inline values")


def package_version() -> str:
    try:
        return importlib.metadata.version("phlo-querymd")
    except importlib.metadata.PackageNotFoundError:
        return "unknown (not installed)"


def main() -> None:
    arguments = sys.argv[1:]
    if arguments[:1] == ["check"]:
        check_main(arguments[1:])
        return
    if arguments[:1] == ["schema"]:
        print(SCHEMA.read_text(encoding="utf-8"), end="")
        return
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Also: `querymd check REPORT` validates without writing; `querymd schema` prints the JSON Schema.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {package_version()}")
    common_arguments(parser)
    parser.add_argument("-o", "--output", type=Path,
                        help="HTML output file; defaults to the report's name with an .html extension")
    parser.add_argument("--pdf", nargs="?", const="", metavar="PDF",
                        help="also print a PDF with Chrome, Chromium or Edge; defaults to the HTML name with .pdf")
    parser.add_argument("--paper", choices=sorted(PAPER), default="a4", help="PDF paper size (default: a4)")
    parser.add_argument("--watch", action="store_true",
                        help="rebuild whenever the report, its library files, sources or evidence change")
    args = parser.parse_args(arguments)
    try:
        overrides = overrides_from(args.param)
    except ValueError as error:
        parser.exit(1, f"Report failed: {error}\n")
    output = args.output or args.report.with_suffix(".html")
    pdf = None if args.pdf is None else Path(args.pdf) if args.pdf else output.with_suffix(".pdf")

    def run() -> bool:
        built = run_with_warnings(lambda: print(build(args.report, output, overrides), flush=True),
                                  strict=args.strict, failure="Report failed")
        if not built or pdf is None:
            return built
        # The HTML report is already written; a PDF failure leaves the previous PDF in place.
        return run_with_warnings(lambda: print(write_pdf(output, pdf, paper=args.paper), flush=True),
                                 strict=False, failure="PDF failed")

    if not args.watch:
        if not run():
            sys.exit(1)
        return
    files = set()
    try:
        while True:
            run()
            files = watched_files(args.report, files)
            current = state(files)
            print(f"Watching {len(files)} files; press Ctrl+C to stop", file=sys.stderr, flush=True)
            while True:
                time.sleep(0.5)
                latest = state(files)
                if latest != current:
                    # Let editors and extract jobs finish writing before rebuilding.
                    time.sleep(0.3)
                    while (settled := state(files)) != latest:
                        latest = settled
                        time.sleep(0.3)
                    break
    except KeyboardInterrupt:
        print("Stopped watching", file=sys.stderr)

if __name__ == "__main__":
    main()
