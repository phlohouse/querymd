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

const specs = {
  light: JSON.parse(document.getElementById("chart-specs").textContent),
  dark: JSON.parse(document.getElementById("chart-dark-specs").textContent),
};
const colourScheme = matchMedia("(prefers-color-scheme: dark)");
const charts = [...document.querySelectorAll("[data-chart]")].map((element) => {
  const target = document.createElement("div");
  target.className = "interactive";
  element.after(target);
  return { element, target, view: null };
});
let rendering = Promise.resolve();

function renderCharts() {
  // Serialize theme changes so an older render cannot overwrite the current theme.
  rendering = rendering.then(async () => {
    await document.fonts.ready;
    const theme = colourScheme.matches ? "dark" : "light";
    await Promise.all(charts.map(async (chart) => {
      const { element, target } = chart;
      const authored = specs[theme][element.dataset.chart];
      // Composite Vega-Lite specs (concat, facet, repeat) keep their authored widths.
      const composite = ["concat", "hconcat", "vconcat", "facet", "repeat"].some((key) => key in authored);
      const spec = composite ? { ...authored } : {
        ...authored,
        width: "container",
        autosize: { type: "fit-x", contains: "padding" },
      };
      if (target.clientWidth < 500 && spec.title) {
        const length = Math.max(20, Math.floor((target.clientWidth - 24) / 9));
        const title = typeof spec.title === "string" ? { text: spec.title } : spec.title;
        spec.title = { ...title };
        if (typeof title.text === "string") spec.title.text = wrapTitle(title.text, length);
        if (typeof title.subtitle === "string") spec.title.subtitle = wrapTitle(title.subtitle, length);
      }
      try {
        if (chart.view) chart.view.finalize();
        const result = await vegaEmbed(target, spec, { actions: false, renderer: "svg" });
        chart.view = result.view;
        element.classList.add("static");
      } catch (error) {
        target.replaceChildren();
        element.classList.remove("static");
        console.error(error);
      }
    }));
  });
}

colourScheme.addEventListener("change", renderCharts);
renderCharts();
