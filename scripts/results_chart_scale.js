// Use Plotly's own coordinates. The seven WebGL lines have no per-point
// calcdata, so convert their UTC dates only once for each plotted array.
const times = new WeakMap();

function visibleRange(plot) {
  const {xaxis, yaxis} = plot._fullLayout;
  const [left, right] = xaxis.range.map(x => xaxis.r2l(x));
  let low = Infinity, high = -Infinity;
  function include(y) {
    if (Number.isFinite(y)) {
      low = Math.min(low, y);
      high = Math.max(high, y);
    }
  }
  // Ordinary logs use log10 coordinates. Signed logs are already transformed.
  const scale = y => yaxis.type === "log" ? Math.log10(y) : y;
  for (const [index, trace] of plot._fullData.entries()) {
    if (trace.visible !== true || trace.yaxis !== "y") continue;
    if (trace.type === "candlestick") {
      // Include both wicks even when only the edge of the UTC interval is visible.
      for (let i = 0; i < trace.customdata.length; ++i) {
        const [start, end] = trace.customdata[i];
        if (start < right && end > left) {
          include(scale(trace.low[i]));
          include(scale(trace.high[i]));
        }
      }
      continue;
    }
    const points = plot.calcdata[index];
    if (trace.type === "bar") {
      for (const bar of points) {
        if (bar.p1 > left && bar.p0 < right && trace.y[bar.i] != null) {
          include(scale(bar.s0));
          include(scale(bar.s1));
        }
      }
      continue;
    }
    let xs;
    if (trace.type === "scattergl") {
      xs = times.get(trace.x);
      if (!xs) {
        xs = trace.x.map(x => x == null ? NaN : xaxis.d2l(x));
        times.set(trace.x, xs);
      }
    }
    const line = trace.mode.includes("lines");
    let prevX = NaN, prevY = NaN;
    for (let i = 0; i < trace.y.length; ++i) {
      const x = xs ? xs[i] : points[i]?.x;
      const y = scale(trace.y[i]);
      if (x >= left && x <= right) include(y);
      // Bound the visible part of a line even between two observations.
      // Never interpolate across a missing value or a break in the calendar.
      if (line && (prevX < left || x > right) && prevX < right && x > left &&
          Number.isFinite(prevX) && Number.isFinite(x) && x > prevX &&
          Number.isFinite(prevY) && Number.isFinite(y)) {
        // A position stays unchanged up to the next execution, even if
        // both of its bounding trades are outside the visible interval.
        const at = edge => trace.line?.shape === "hv" ? prevY :
          prevY + (edge - prevX) / (x - prevX) * (y - prevY);
        if (prevX < left) include(at(left));
        if (x > right) include(at(right));
      }
      prevX = x;
      prevY = y;
    }
  }
  if (low > high) return null;
  const pad = (high - low) * 0.08 || (yaxis.type === "log" ? 0.05 : Math.abs(low) * 0.05 || 0.5);
  return [low - pad, high + pad];
}

// Between powers of ten a signed-log chart can have no labels at all.
// Pick a few round values in the original units, then position them on the curve.
function signedTicks(range, original) {
  if (!range || original["yaxis.tickvals"].filter(v => v >= range[0] && v <= range[1]).length >= 2)
    return original;
  const [lo, hi] = range.map(v => Math.sign(v) * Math.expm1(Math.abs(v)));
  const unit = 10 ** Math.floor(Math.log10((hi - lo) / 4));
  const step = [1, 2, 5, 10].find(n => n * unit >= (hi - lo) / 4) * unit;
  const first = Math.ceil(lo / step);
  const ticks = Array.from({length: 5}, (_, i) => (first + i) * step).filter(v => v <= hi);
  return {
    "yaxis.tickvals": ticks.map(v => Math.sign(v) * Math.log1p(Math.abs(v))),
    "yaxis.ticktext": ticks.map(v => String(Number(v.toPrecision(12)))),
  };
}

export default function() {
  const bound = new Map();
  function attach(event) {
    const plot = event.target.closest?.(".js-plotly-plot");
    if (!plot?._fullLayout?.meta?.fitY || !window.Plotly || bound.has(plot)) return;
    const initial = plot._fullLayout.xaxis.range.slice();
    let frame, originalTicks;
    function fit() {
      frame = null;
      if (!plot.isConnected || !plot._fullLayout?.meta?.fitY) return;
      const {xaxis, yaxis, meta} = plot._fullLayout;
      const reset = xaxis.autorange || xaxis.range.every((x, i) => x === initial[i]);
      const range = reset ? null : visibleRange(plot);
      if (reset ? yaxis.autorange : !range || range.every((v, i) => v === yaxis.range[i])) return;
      const change = reset ? {"yaxis.autorange": true} : {"yaxis.range": range};
      if (meta.scale === "symlog") {
        originalTicks ??= {"yaxis.tickvals": yaxis.tickvals, "yaxis.ticktext": yaxis.ticktext};
        Object.assign(change, signedTicks(range, originalTicks));
      }
      window.Plotly.relayout(plot, change);
    }
    function schedule() {
      if (!frame) frame = requestAnimationFrame(fit);
    }
    function relayout(changes) {
      // A minute window arrives with its own data and autorange. Fitting the
      // old data first would move Y twice for every wheel gesture.
      if (!plot.layout.meta?.minuteZoom && Object.keys(changes).some(k => k.startsWith("xaxis."))) schedule();
    }
    function restyle([changes]) {
      if ("visible" in changes) schedule();
    }
    plot.on("plotly_relayout", relayout);
    plot.on("plotly_restyle", restyle);
    bound.set(plot, () => {
      cancelAnimationFrame(frame);
      plot.removeListener?.("plotly_relayout", relayout);
      plot.removeListener?.("plotly_restyle", restyle);
    });
  }
  // Bind only the charts the user actually interacts with.
  const events = ["pointerover", "pointerdown", "wheel"];
  for (const name of events) document.addEventListener(name, attach, {capture:true, passive:true});
  return () => {
    for (const name of events) document.removeEventListener(name, attach, true);
    for (const cleanup of bound.values()) cleanup();
  };
}
