// Update the native Streamlit plot in place. Keep the objects used by its
// resize/fullscreen handlers so the next gesture cannot restore an old view.
export default function({data}) {
  if (!data) return;
  const {layout, data: traces} = JSON.parse(data);
  const plot = [...document.querySelectorAll(".js-plotly-plot")].find(
    p => p.layout?.meta?.minuteZoom === layout.meta.minuteZoom);
  if (!plot) return;

  const view = plot.gridWindow;
  if (view) {
    // A slower response may arrive after another zoom.
    if (view.lo !== layout.meta.lo || view.hi !== layout.meta.hi) return;
    layout.xaxis.range = view.range.slice();
  }
  const current = plot.layout;
  for (const key of ["width", "height", "margin", "dragmode", "template"])
    layout[key] = current[key];
  if (current.title && layout.title) layout.title = {...current.title, ...layout.title};
  plot.data.splice(0, plot.data.length, ...traces);
  Object.assign(current, layout);
  window.Plotly.react(plot, plot.data, current);
}
