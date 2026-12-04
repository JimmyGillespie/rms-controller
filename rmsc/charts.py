"""Altair charts (already bundled with Streamlit). Pure functions: DataFrame in, chart out."""
from __future__ import annotations

import altair as alt
import pandas as pd

INK, MUTED, GRID = "#14213D", "#5B6478", "#E6E9F0"
FONT = "Segoe UI, Helvetica Neue, Arial, sans-serif"
RP_TICKS = [2, 5, 10, 25, 50, 100, 250, 500, 1000, 5000, 10000]
CURVE_COLORS = {"AEP": "#0B2545", "OEP": "#C8434B", "TCE_AEP": "#2A9D8F", "TCE_OEP": "#B5651D"}
MONEY = "replace(replace(replace(format(datum.value, '.3~s'), 'G', 'B'), 'k', 'K'), 'm', 'm')"


def fmt_money(v, dec: int = 1) -> str:
    if v is None or (isinstance(v, float) and v != v):
        return "-"
    a = abs(v)
    if a >= 1e9:
        return f"{v / 1e9:,.{dec}f}B"
    if a >= 1e6:
        return f"{v / 1e6:,.{dec}f}M"
    if a >= 1e3:
        return f"{v / 1e3:,.0f}K"
    return f"{v:,.0f}"


def _finish(chart, height: int, title=None):
    if title:
        chart = chart.properties(title=alt.TitleParams(title, anchor="start", fontSize=14, color=INK, font=FONT, offset=10))
    return (chart.properties(height=height, width="container", padding={"left": 6, "right": 14, "top": 8, "bottom": 6})
            .configure_view(strokeWidth=0)
            .configure_axis(labelFont=FONT, titleFont=FONT, labelFontSize=11, titleFontSize=11, labelColor=MUTED,
                            titleColor=MUTED, gridColor=GRID, domainColor="#B8BFCC", tickColor="#B8BFCC", titleFontWeight="normal")
            .configure_legend(labelFont=FONT, titleFont=FONT, labelFontSize=11, labelColor=INK, orient="bottom", title=None))


def ep_chart(df: pd.DataFrame, title=None, currency: str = "", y_log: bool = False, height: int = 380, mark_rp: int = 250):
    """df: Return period, Curve, Loss. One line per curve type, return period on a log axis, the 250-year marked."""
    curves = list(dict.fromkeys(df["Curve"]))
    color = alt.Color("Curve:N", sort=curves, scale=alt.Scale(domain=curves, range=[CURVE_COLORS.get(c, "#2F6DB5") for c in curves]))
    x = alt.X("Return period:Q", scale=alt.Scale(type="log", domain=[2, 10000], nice=False),
              axis=alt.Axis(values=RP_TICKS, format=",d", title="Return period (years)", labelOverlap="greedy"))
    y_scale = alt.Scale(type="symlog", constant=1000) if y_log else alt.Scale(zero=True, nice=True)
    y = alt.Y("Loss:Q", scale=y_scale, axis=alt.Axis(labelExpr=MONEY, title=f"Loss {currency}".strip()))
    tip = [alt.Tooltip("Curve:N"), alt.Tooltip("Return period:Q", format=",d"), alt.Tooltip("Loss:Q", format=",.0f")]
    base = alt.Chart(df).encode(x=x, y=y, color=color, tooltip=tip)
    rule = alt.Chart(pd.DataFrame({"rp": [mark_rp]})).mark_rule(strokeDash=[5, 4], color="#8791A5").encode(
        x=alt.X("rp:Q", scale=alt.Scale(type="log", domain=[2, 10000], nice=False)))
    return _finish(alt.layer(rule, base.mark_line(strokeWidth=3, interpolate="monotone"),
                             base.mark_point(filled=True, size=60, opacity=1)), height, title)


def rds_chart(df: pd.DataFrame, title=None, currency: str = ""):
    """df: Event, Loss (events with a loss only)."""
    d = df.sort_values("Loss", ascending=False)
    order = d["Event"].tolist()
    d = d.assign(Label=d["Loss"].map(fmt_money))
    base = alt.Chart(d).encode(y=alt.Y("Event:N", sort=order, axis=alt.Axis(title=None, labelColor=INK, labelFontSize=12,
                                                                          ticks=False, domain=False, labelLimit=260)))
    bars = base.mark_bar(cornerRadiusEnd=3, height=20, color="#2F6DB5").encode(
        x=alt.X("Loss:Q", axis=alt.Axis(labelExpr=MONEY, title=f"Event loss {currency}".strip()),
                scale=alt.Scale(domain=[0, float(d["Loss"].max() or 1) * 1.25])),
        tooltip=[alt.Tooltip("Event:N"), alt.Tooltip("Loss:Q", format=",.0f")])
    text = base.mark_text(align="left", dx=6, fontSize=11, color=INK, font=FONT).encode(x="Loss:Q", text="Label:N")
    return _finish(bars + text, max(120, 34 * len(d) + 50), title)


def top_bar(df: pd.DataFrame, label: str, value: str, title=None, height=None):
    d = df.sort_values(value, ascending=False)
    order = d[label].astype(str).tolist()
    d = d.assign(**{label: d[label].astype(str), "Text": d[value].map(fmt_money)})
    base = alt.Chart(d).encode(y=alt.Y(f"{label}:N", sort=order, axis=alt.Axis(title=None, labelColor=INK, labelFontSize=12,
                                                                              ticks=False, domain=False, labelLimit=240)))
    bars = base.mark_bar(cornerRadiusEnd=3, height=18, color="#B5651D").encode(
        x=alt.X(f"{value}:Q", axis=alt.Axis(labelExpr=MONEY, title=value), scale=alt.Scale(domain=[0, float(d[value].max() or 1) * 1.25])),
        tooltip=[alt.Tooltip(f"{label}:N"), alt.Tooltip(f"{value}:Q", format=",.0f")])
    text = base.mark_text(align="left", dx=6, fontSize=11, color=INK, font=FONT).encode(x=f"{value}:Q", text="Text:N")
    return _finish(bars + text, height or max(110, 30 * len(d) + 50), title)
