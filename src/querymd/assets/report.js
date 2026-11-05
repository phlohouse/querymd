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

function themedSpec(name, theme, width) {
  const authored = specs[name];
  const dataset = authored.data.name;
  // Composite Vega-Lite specs (concat, facet, repeat) keep their authored widths.
  const composite = ["concat", "hconcat", "vconcat", "facet", "repeat"].some((key) => key in authored);
  const spec = {
    ...authored,
    config: merge(themes[theme], authored.config || {}),
    datasets: { [dataset]: datasets[dataset] },
  };
  if (!composite) {
    spec.width = "container";
    spec.autosize = { type: "fit-x", contains: "padding" };
  }
  if (width < 500 && spec.title) {
    const length = Math.max(20, Math.floor((width - 24) / 9));
    const title = typeof spec.title === "string" ? { text: spec.title } : spec.title;
    spec.title = { ...title };
    if (typeof title.text === "string") spec.title.text = wrapTitle(title.text, length);
    if (typeof title.subtitle === "string") spec.title.subtitle = wrapTitle(title.subtitle, length);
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
        const spec = themedSpec(chart.name, theme, target.clientWidth);
        const result = await vegaEmbed(target, spec, { actions: false, renderer: "svg" });
        chart.view = result.view;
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

// "Query and data" links download the single embedded copy of each CSV, kept in the footer.
document.addEventListener("click", (event) => {
  const link = event.target.closest("[data-download]");
  const file = link && document.getElementById(`data-${link.dataset.download}`);
  if (!file) return;
  event.preventDefault();
  file.click();
});
