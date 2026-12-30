"""Daily UTC TP markers with minute detail for narrow Plotly time ranges."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import plotly.graph_objects as go  # type: ignore[import-untyped]
import streamlit as st

from scripts.results_accounting import DAY

VENUE_TP = "#0D9488"
GLOBAL_TP = "#F43F5E"

# Plotly owns all mouse gestures, axis calculations and reset. Only replace
# the TP data when the visible UTC calendar changes. The same minute lists
# serve all financial panels, without sending them in every chart's JSON.
_tp_detail = st.components.v2.component(
    "grid_tp_resolution",
    js="""
export default function({data}) {
  const bound = new Map();
  const utc = s => Date.parse(s.replace(" ", "T").replace(/(Z|[+]00:00)$/, "") + "Z");
  function attach(event) {
    const plot = event.target.closest?.(".js-plotly-plot");
    if (!plot?.on || !plot.data || !window.Plotly || bound.has(plot)) return;
    const ids = plot.data.flatMap((t,i) => t.meta?.tp ? [i] : []);
    if (!ids.length) return;
    let shown = "days";
    function refresh() {
      const range = plot.layout.xaxis.range;
      if (!range) return;
      const [a,b] = range.map(utc);
      const fine = b-a <= 7*86400000;
      const key = fine ? [Math.floor(a/86400000), Math.floor(b/86400000)].join("/") : "days";
      if (key === shown) return;
      shown = key;
      const x = [], y = [], opacity = [];
      for (const id of ids) {
        const kind = plot.data[id].meta.tp;
        const stamps = (data[kind] || []).flatMap(([day, minutes]) => {
          if (!fine) return [day+"T12:00"];
          const start = Date.parse(day);
          return start <= b && start+86400000 > a ? minutes.map(m=>day+"T"+m) : [];
        });
        if (stamps.length) stamps.push(stamps.at(-1));
        x.push(stamps);
        y.push(stamps.map((_,i)=>i%2 ? 1.02 : -0.02));
        opacity.push(kind === "global" ? (fine ? 0.55 : 0.22) : (fine ? 0.4 : 0.13));
      }
      window.Plotly.restyle(plot, {x, y, opacity}, ids);
    }
    plot.on("plotly_relayout", refresh);
    bound.set(plot,refresh);
    refresh();
  }
  document.addEventListener("pointerover",attach);
  return () => {
    document.removeEventListener("pointerover",attach);
    for (const [plot, fn] of bound) plot.removeListener?.("plotly_relayout",fn);
  };
}
""",
)


def tp_layers(
    events: Sequence[dict[str, Any]],
    dates: Sequence[int],
    scope: str,
    *,
    venue: bool,
    portfolio: bool,
    minute: bool = False,
) -> list[go.Scatter]:
    """Share coincident markers. Counts, venues and phases stay on the event chart."""
    if not dates or not (venue or portfolio):
        return []
    selected = set(dates)
    days: dict[str, dict[int, set[str]]] = {"venue": {}, "global": {}}
    for event in events:
        name = event["scope"]
        if name == "Портфель":
            if not portfolio:
                continue
            kind = "global"
        elif venue and (scope == "total" or scope.upper() == name):
            kind = "venue"
        else:
            continue
        t = event["minute"].astimezone(UTC)
        ms = int(t.timestamp()) * 1000
        day = ms if minute else ms - ms % DAY
        if day in selected:
            days[kind].setdefault(day, set()).add(t.strftime("%H:%M"))
    detail = {}
    layers = []
    for kind, series in days.items():
        if not series:
            continue
        stamps = [datetime.fromtimestamp(t // 1000, UTC) for t in sorted(series)]
        if not minute:
            stamps = [t.replace(hour=12) for t in stamps]
            detail[kind] = [
                (t.date().isoformat(), sorted(minutes))
                for t, (_, minutes) in zip(stamps, sorted(series.items()), strict=True)
            ]
        total = kind == "global"
        # A single vertical-step path per type. Its horizontal connections
        # are clipped outside the [0,1] auxiliary axis, independent of price.
        layers.append(
            go.Scatter(
                name="Глобальный TP" if total else "Биржевой TP",
                meta=dict(tp=kind),
                x=[*stamps, stamps[-1]],
                y=[1.02 if i % 2 else -0.02 for i in range(len(stamps) + 1)],
                yaxis="y2",
                mode="lines",
                line=dict(
                    color=GLOBAL_TP if total else VENUE_TP,
                    width=1.2 if total else 0.8,
                    dash="dash" if total else "solid",
                    shape="vh",
                    simplify=False,
                ),
                opacity=(0.55 if total else 0.4) if minute else (0.22 if total else 0.13),
                showlegend=True,
                hoverinfo="skip",
            )
        )
    if detail:
        _tp_detail(data=detail, key="grid_tp_minutes")
    return layers
