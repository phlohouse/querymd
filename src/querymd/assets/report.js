function wrapTitle(text, length) {
  const lines = [""];
  for (const word of text.split(" ")) {
    const index = lines.length - 1;
    if (lines[index] && lines[index].length + word.length + 1 > length) {
      lines.push(word);
    } else {
      lines[index] += (lines[index] ? " " : "") + word;
    }
  }
  return lines;
}

function merge(base, override) {
  const result = { ...base };
  for (const [key, value] of Object.entries(override)) {
    const nested = value && typeof value === "object" && !Array.isArray(value);
    result[key] = nested && result[key] && typeof result[key] === "object" ? merge(result[key], value) : value;
  }
  return result;
}

function read(id) {
  return JSON.parse(document.getElementById(id).textContent);
}

// Each query's rows are stored once; every chart names the dataset it draws.
const specs = read("chart-specs");
const datasets = Object.fromEntries(Object.entries(read("chart-data")).map(([name, { columns, values }]) => [
  name, values.map((row) => Object.fromEntries(columns.map((column, index) => [column, row[index]]))),
]));
const themes = read("chart-themes");
const colourScheme = matchMedia("(prefers-color-scheme: dark)");
const charts = [...document.querySelectorAll("[data-chart]")].map((element) => {
  const target = document.createElement("div");
  target.className = "interactive";
  element.after(target);
  const name = element.dataset.chart;
  const exports = element.closest("figure").querySelector(".exports");
  const chart = { element, target, name, exports, view: null };
  for (const button of exports.querySelectorAll("[data-export]")) {
    button.addEventListener("click", () => download(chart, button.dataset.export));
  }
  return chart;
});
let rendering = Promise.resolve();

async function download(chart, format) {
  if (!chart.view) return;
  const link = document.createElement("a");
  link.href = await chart.view.toImageURL(format, format === "png" ? 2 : 1);
  link.download = `${chart.name}.${format}`;
  link.click();
}

const COMPOSITE_KEYS = ["concat", "hconcat", "vconcat", "facet", "repeat"];
// Vega-Lite's default panel width when a composite chart's panels set none.
const DEFAULT_PANEL_WIDTH = 200;
// Panels never shrink below this; narrower screens scroll the chart sideways instead.
const MIN_PANEL_WIDTH = 120;

function isComposite(spec) {
  // A row, column or facet encoding facets a unit spec: its width is per panel.
  const encoding = spec.encoding || {};
  return COMPOSITE_KEYS.some((key) => key in spec) || ["row", "column", "facet"].some((key) => key in encoding);
}

// Every panel of a composite chart, as the spec nodes whose width sets that panel's width.
function panels(spec) {
  if (spec.spec) return panels(spec.spec);
  for (const key of ["concat", "hconcat", "vconcat"]) {
    if (Array.isArray(spec[key])) return spec[key].flatMap(panels);
  }
  return [spec];
}

// Copy of a composite spec with every panel's authored width multiplied by `scale`.
function scaledSpec(spec, scale) {
  const copy = structuredClone(spec);
  for (const panel of panels(copy)) {
    const width = typeof panel.width === "number" ? panel.width : DEFAULT_PANEL_WIDTH;
    panel.width = Math.max(MIN_PANEL_WIDTH, Math.round(width * scale));
  }
  return copy;
}

async function measuredWidth(spec) {
  // No renderer: Vega lays the chart out without drawing it.
  const { view } = await vegaEmbed(document.createElement("div"), spec, { actions: false, renderer: "none" });
  const padding = view.padding();
  const width = view._viewWidth + padding.left + padding.right;
  view.finalize();
  return width;
}

// Composite charts cannot use width "container", so scale their panels until the chart fills `available`.
// Axes, legends and gaps keep their size, so the total width is linear in the panel scale.
async function fitComposite(spec, available) {
  const [one, two] = [await measuredWidth(scaledSpec(spec, 1)), await measuredWidth(scaledSpec(spec, 2))];
  if (!(one > 0) || !(two > one)) return spec;
  const perScale = two - one;
  const fixed = one - perScale;
  let scale = (available - fixed) / perScale;
  // Panels clamped to their minimum or of unequal width can break linearity; shrink until it fits.
  for (let attempt = 0; attempt < 3; attempt++) {
    const width = await measuredWidth(scaledSpec(spec, scale));
    if (width <= available + 1) break;
    scale *= (available - fixed) / (width - fixed);
  }
  return scaledSpec(spec, scale);
}

async function themedSpec(name, theme, width) {
  const authored = specs[name];
  const dataset = authored.data.name;
  let spec = {
    ...authored,
    config: merge(themes[theme], authored.config || {}),
    datasets: { [dataset]: datasets[dataset] },
  };
  if (width < 500 && spec.title) {
    const length = Math.max(20, Math.floor((width - 24) / 9));
    const title = typeof spec.title === "string" ? { text: spec.title } : spec.title;
    spec.title = { ...title };
    if (typeof title.text === "string") spec.title.text = wrapTitle(title.text, length);
    if (typeof title.subtitle === "string") spec.title.subtitle = wrapTitle(title.subtitle, length);
  }
  if (isComposite(authored)) {
    spec = await fitComposite(spec, width);
  } else {
    spec.width = "container";
    spec.autosize = { type: "fit-x", contains: "padding" };
  }
  return spec;
}

function renderCharts() {
  // Serialize theme changes so an older render cannot overwrite the current theme.
  rendering = rendering.then(async () => {
    await document.fonts.ready;
    const theme = colourScheme.matches ? "dark" : "light";
    await Promise.all(charts.map(async (chart) => {
      const { element, target, exports } = chart;
      try {
        if (chart.view) chart.view.finalize();
        const spec = await themedSpec(chart.name, theme, target.clientWidth);
        const result = await vegaEmbed(target, spec, { actions: false, renderer: "svg" });
        chart.view = result.view;
        chart.width = target.clientWidth;
        element.classList.add("static");
        exports.hidden = false;
      } catch (error) {
        chart.view = null;
        target.replaceChildren();
        element.classList.remove("static");
        exports.hidden = true;
        console.error(error);
      }
    }));
  });
}

colourScheme.addEventListener("change", renderCharts);
renderCharts();

// Charts refit when the document width changes, from the window or the width handle.
let resizeTimer;
new ResizeObserver(() => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => {
    // Single views follow their container on a window resize event; composite charts are refitted.
    window.dispatchEvent(new Event("resize"));
    if (charts.some((chart) => chart.view && isComposite(specs[chart.name]) && chart.width !== chart.target.clientWidth)) {
      renderCharts();
    }
  }, 150);
}).observe(document.querySelector(".content"));

// Drag the handle on the right edge to set the document width; double-click goes back to full width.
const WIDTH_KEY = "querymd.documentWidth";
const MIN_DOCUMENT_WIDTH = 480;
const paper = document.querySelector(".paper");
const content = document.querySelector(".content");

function setDocumentWidth(width) {
  const full = !width || width >= document.documentElement.clientWidth;
  if (full) paper.style.removeProperty("--doc-width");
  else paper.style.setProperty("--doc-width", `${Math.round(width)}px`);
  try {
    if (full) localStorage.removeItem(WIDTH_KEY);
    else localStorage.setItem(WIDTH_KEY, String(Math.round(width)));
  } catch {
    // Storage can be blocked for local files; the width still applies to this view.
  }
}

if (content) {
  const handle = document.createElement("div");
  handle.className = "width-handle";
  handle.title = "Drag to change the document width; double-click for full width";
  handle.setAttribute("role", "separator");
  handle.setAttribute("aria-orientation", "vertical");
  handle.innerHTML = '<span class="grip"></span>';
  content.append(handle);
  try {
    setDocumentWidth(Number(localStorage.getItem(WIDTH_KEY)) || 0);
  } catch {
    // No stored width.
  }
  handle.addEventListener("pointerdown", (event) => {
    event.preventDefault();
    handle.setPointerCapture(event.pointerId);
    handle.classList.add("dragging");
    document.body.classList.add("resizing");
  });
  handle.addEventListener("pointermove", (event) => {
    if (!handle.hasPointerCapture(event.pointerId)) return;
    // The document stays centred, so its width is twice the pointer's distance from the centre.
    const centre = document.documentElement.clientWidth / 2;
    const handleInset = content.getBoundingClientRect().right - handle.getBoundingClientRect().left - 8;
    setDocumentWidth(Math.max(MIN_DOCUMENT_WIDTH, 2 * (event.clientX - centre + handleInset)));
  });
  const stop = (event) => {
    if (handle.hasPointerCapture(event.pointerId)) handle.releasePointerCapture(event.pointerId);
    handle.classList.remove("dragging");
    document.body.classList.remove("resizing");
  };
  handle.addEventListener("pointerup", stop);
  handle.addEventListener("pointercancel", stop);
  handle.addEventListener("dblclick", () => setDocumentWidth(0));
}

// "Query and data" links download the single embedded copy of each CSV, kept in the footer.
document.addEventListener("click", (event) => {
  const link = event.target.closest("[data-download]");
  const file = link && document.getElementById(`data-${link.dataset.download}`);
  if (!file) return;
  event.preventDefault();
  file.click();
});
