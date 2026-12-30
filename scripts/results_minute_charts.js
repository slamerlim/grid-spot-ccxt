// Plotly owns zoom gestures. Only the active plot requests a new UTC window.
// The component sends times and legend state only, never a source or file path.
export default function({data, setStateValue}) {
  let plot, timer;
  function request(full=false) {
    clearTimeout(timer);
    const target = plot;
    if (!target?.isConnected || target._fullLayout?.meta?.minuteZoom !== data.id) return;
    const {xaxis, meta} = target._fullLayout;
    const [a,b] = xaxis.range.map(x=>xaxis.r2l(x));
    if (!Number.isFinite(a) || !Number.isFinite(b)) return;

    // Read complete minutes but keep the precise range selected in Plotly.
    const lo = full ? data.start : Math.max(data.start, Math.floor(a/60000)*60000);
    const hi = full ? data.end : Math.min(data.end, Math.ceil(b/60000)*60000);
    const range = full ? [lo,hi].map(t=>new Date(t).toISOString()) : xaxis.range.slice();
    const previous = target.gridWindow || meta;
    target.gridWindow = {lo, hi, range};
    if (lo === meta.lo && hi === meta.hi && previous.lo === lo && previous.hi === hi) {
      if (full && (a !== lo || b !== hi)) window.Plotly.relayout(target, {"xaxis.range":range});
      return;
    }
    const update = () => {
      const hidden = target.data.filter(t=>t.visible==="legendonly").map(t=>t.name);
      setStateValue("window", {lo, hi, hidden});
    };
    if (full) update();
    else timer = setTimeout(update, 250);
  }
  function relayout(changes) {
    if (Object.keys(changes).some(k=>k.startsWith("xaxis.")))
      request(!!changes["xaxis.autorange"]);
  }
  function reset() {
    request(true);
    return false;
  }
  function detach() {
    clearTimeout(timer);
    plot?.removeListener?.("plotly_relayout", relayout);
    plot?.removeListener?.("plotly_doubleclick", reset);
  }
  function attach(event) {
    const target = event.target.closest?.(".js-plotly-plot");
    if (!target?.on || target._fullLayout?.meta?.minuteZoom !== data.id) return;
    if (plot !== target) {
      detach();
      plot = target;
      plot.on("plotly_relayout", relayout);
      plot.on("plotly_doubleclick", reset);
    }
    if (event.type==="click" && event.target.closest?.('[data-attr="zoom"][data-val="reset"]'))
      request(true);
  }
  const events = ["pointerover", "pointerdown", "wheel", "click"];
  for (const name of events) document.addEventListener(name, attach, {capture:true, passive:true});
  return () => {
    for (const name of events) document.removeEventListener(name, attach, true);
    detach();
  };
}
