"""Shared Streamlit helpers: connection panel, key boxes, file reading, downloads, the analysis picker."""
from __future__ import annotations

import html as _html
import io
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

import pandas as pd
import streamlit as st

from ..config import DEFAULT_HOST, clean_key, env_lookup, fingerprint, redact
from ..http import Http
from ..riskdata import RiskData, analyses_frame
from ..saver import Saver

ss = st.session_state


def _ver(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3]) or (0,)


# Streamlit 1.50+ takes width="stretch"; older versions take use_container_width.
STRETCH = {"width": "stretch"} if _ver(st.__version__) >= (1, 50) else {"use_container_width": True}

MIME = {"csv": "text/csv", "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "json": "application/json",
        "zip": "application/zip", "txt": "text/plain"}


@dataclass
class Conn:
    host: str
    li_key: str
    risk_key: str
    verify: bool = True
    resource_group_id: str = ""

    def http(self) -> Http:
        return Http(verify=self.verify)

    def risk(self) -> RiskData:
        return RiskData(self.http(), self.host, self.risk_key, self.resource_group_id)


# ---------------------------------------------------------------------------------------------- settings
def secret(name: str, default: str = "") -> str:
    """Streamlit Secrets first, then the environment (Posit Connect: the Vars tab)."""
    try:
        v = st.secrets.get(name, None)
    except Exception:                                                         # noqa: BLE001
        v = None
    if v not in (None, ""):
        return str(v).strip()
    return env_lookup(name)[0].strip() or default


@st.cache_resource(show_spinner=False)
def get_saver() -> Saver:
    return Saver.from_env()


def key_box(label: str, name: str, help_text: str) -> str:
    """API key control. A key saved as an environment variable is USED and no input box is drawn for it (so a browser
    cannot autofill a saved login into it). A box appears only when nothing is saved or 'Use a different key' is ticked."""
    saved = clean_key(secret(name))
    if saved:
        st.markdown(f"**{label}**  \n:green[ready] using `{name}` ({fingerprint(saved)})")
        if st.checkbox("Use a different key for this session", key=f"ovr_{name}"):
            typed = clean_key(st.text_input(label + " (this session only)", type="password", key=f"typed_{name}", autocomplete="off"))
            if typed:
                return typed
        return saved
    typed = clean_key(st.text_input(label, type="password", help=help_text, key=f"typed_{name}", autocomplete="off",
                                    placeholder=f"paste the key, or set {name} as an environment variable"))
    if not typed:
        st.caption(f":red[missing] No environment variable called `{name}` was found. After adding it (Posit Connect: Vars tab), reload.")
    return typed


def connection_panel() -> Conn:
    keys_ok = all(clean_key(secret(n)) for n in ("LI_API_KEY", "RISKDATA_API_KEY"))
    with st.expander("Connection and API keys", expanded=not keys_ok):
        host = st.text_input("RMS host", value=secret("RMS_HOST") or DEFAULT_HOST,
                             help="Your tenant's RMS host, shared by every API below.")
        c1, c2 = st.columns(2)
        with c1:
            li_key = key_box("Location Intelligence key", "LI_API_KEY", "Geocoder, reverse geocoder and the hazard lookups (li/* endpoints).")
        with c2:
            risk_key = key_box("Risk Data key", "RISKDATA_API_KEY",
                               "EDM / analysis lists, import, geocode and hazard jobs, delete, results, ELT.")
        verify = secret("RC_VERIFY_SSL", "1").lower() not in ("0", "false", "no")
        rg = st.text_input("Resource group ID (optional)", value=secret("RMS_RESOURCE_GROUP_ID"), key="rg_id",
                           help="Sent with delete and import calls. Leave blank to use the one RMS lists for your key (or the built-in default). "
                                "Can also be set as RMS_RESOURCE_GROUP_ID.")
        conn = Conn(host=host.strip(), li_key=li_key, risk_key=risk_key, verify=verify, resource_group_id=rg.strip())
        if st.button("Test connections", key="conn_test_btn"):
            ss["conn_test"] = test_connections(conn)
        for r in ss.get("conn_test", []):
            tag = ":green[OK]" if r["ok"] else ":red[Failed]"
            st.markdown(f"{tag} **{r['name']}** - {r['detail']}")
        st.caption("Keys are never written to disk, logs or exported files. Saved results go to: " + get_saver().label)
    return conn


def test_connections(conn: Conn) -> list:
    out = []
    http = conn.http()
    if not conn.li_key:
        out.append({"name": "Location Intelligence", "ok": False, "detail": "no key set"})
    else:
        r = http.post(f"https://{conn.host}/li/geocode/latest", conn.li_key,
                      {"countryScheme": "ISO2A", "countryCode": "US", "cityName": "Newark", "admin1Code": "CA"})
        out.append({"name": "Location Intelligence (one test geocode)", "ok": r.status == 200,
                    "detail": "key accepted" if r.status == 200 else redact(f"HTTP {r.status}: {r.text[:160]}", conn.li_key)})
    if not conn.risk_key:
        out.append({"name": "Risk Data", "ok": False, "detail": "no key set"})
    else:
        rd = conn.risk()
        r = http.get(f"{rd.base}/exposures?limit=1", conn.risk_key)
        out.append({"name": "Risk Data (read one EDM)", "ok": r.status == 200,
                    "detail": "key accepted" if r.status == 200 else redact(f"HTTP {r.status}: {r.text[:160]}", conn.risk_key)})
        if r.status == 200:
            rg = rd.resource_group_id()
            out.append({"name": "Resource group (sent with delete and import)", "ok": bool(rg), "detail": f"{rg[:8]}... - {rd.rg_source}"})
    return out


# ---------------------------------------------------------------------------------------------- layout
def title(text: str, sub: str = "") -> None:
    st.markdown(f'<div class="pg-title">{_html.escape(text)}</div>' + (f'<div class="pg-sub">{_html.escape(sub)}</div>' if sub else ""),
                unsafe_allow_html=True)


def section(text: str) -> None:
    st.markdown(f'<div class="h-sec">{_html.escape(text)}</div>', unsafe_allow_html=True)


def kpis(items: list) -> None:
    """items: [(label, value, caption, colour)]"""
    cards = "".join(
        f'<div class="kpi" style="border-left-color:{c}"><div class="kl">{_html.escape(str(l))}</div>'
        f'<div class="kv">{_html.escape(str(v))}</div><div class="kc">{_html.escape(str(cap))}</div></div>'
        for l, v, cap, c in items)
    st.markdown(f'<div class="kpis">{cards}</div>', unsafe_allow_html=True)


def need_key(conn: Conn, which: str) -> bool:
    """True when the key is present; otherwise shows the reason."""
    key, name = (conn.li_key, "LI_API_KEY") if which == "li" else (conn.risk_key, "RISKDATA_API_KEY")
    if not key:
        st.warning(f"Set {name} (Posit Connect: Vars tab) and reload, or open 'Connection and API keys' at the top.")
        return False
    return True


# ---------------------------------------------------------------------------------------------- files
def read_table(uploaded) -> Optional[pd.DataFrame]:
    """CSV or Excel upload -> DataFrame of text (leading zeros stay)."""
    if uploaded is None:
        return None
    name = uploaded.name.lower()
    try:
        if name.endswith(".csv"):
            data = uploaded.getvalue()
            for enc in ("utf-8-sig", "latin-1"):
                try:
                    return pd.read_csv(io.BytesIO(data), dtype=str, keep_default_na=False, encoding=enc)
                except UnicodeDecodeError:
                    continue
        return pd.read_excel(io.BytesIO(uploaded.getvalue()), dtype=str, keep_default_na=False)
    except Exception as exc:                                                  # noqa: BLE001
        st.error(f"Could not read {uploaded.name}: {exc}")
        return None


def downloads(feature: str, label: str, files: dict, info: Optional[dict] = None, key: str = "dl",
              save_files: Optional[dict] = None) -> None:
    """One download button per file plus 'Save a copy on the server'. files = {file name: bytes}.
    save_files (optional) is what the save button writes when it should differ from the download buttons (e.g. many loose files)."""
    if not files:
        return
    cols = st.columns(min(len(files), 4) + 1)
    for i, (name, data) in enumerate(files.items()):
        ext = name.rsplit(".", 1)[-1].lower()
        cols[i % (len(cols) - 1)].download_button(f"Download {name}", data=data, file_name=name, mime=MIME.get(ext, "application/octet-stream"),
                                                  key=f"{key}_{name}", **STRETCH)
    if cols[-1].button("Save a copy on the server", key=f"{key}_save", **STRETCH,
                       help="Writes these files to a timestamped folder (see the Saved files screen). API keys are never written."):
        res = get_saver().save(feature, label, save_files or files, info)
        if res["folders"]:
            st.success("Saved to " + "; ".join(res["folders"]))
        else:
            st.error("Could not save: " + res["error"] + " Use the download buttons instead.")


def arrow_safe(df: pd.DataFrame) -> pd.DataFrame:
    """Streamlit tables cannot show a column that mixes text and numbers: turn such columns into text (display only)."""
    if df is None or df.empty:
        return df
    out = df
    for c in df.columns:
        if df[c].dtype == object:
            kinds = {type(v) for v in df[c] if v is not None and v == v}
            if len(kinds) > 1:
                if out is df:
                    out = df.copy()
                out[c] = df[c].map(lambda v: "" if v is None or v != v else str(v))
    return out


def dataframe(df: pd.DataFrame, **kw):
    """st.dataframe that never fails on mixed-type columns."""
    return st.dataframe(arrow_safe(df), **kw)


def colsig(columns) -> str:
    """Short signature of a column set: widgets keyed with it start fresh (and re-guess) when a different file arrives."""
    import hashlib
    return hashlib.md5("|".join(map(str, columns)).encode("utf-8")).hexdigest()[:6]


def numeric_cfg(df: pd.DataFrame, id_cols=("analysisId", "appAnalysisId", "exposureId", "exposureResourceId", "Location ID")) -> dict:
    return {c: st.column_config.NumberColumn(c, format="%d") for c in id_cols if c in df.columns and pd.api.types.is_numeric_dtype(df[c])}


# ---------------------------------------------------------------------------------------------- analyses cache + picker
PICK_COLS = ["analysisId", "appAnalysisId", "analysisName", "createDate", "peril", "exposureName", "engineType", "isGroup",
             "analysisStatus", "username"]


def load_analyses(conn: Conn, filter_text: str = "", max_rows: Optional[int] = None) -> Optional[pd.DataFrame]:
    rd = conn.risk()
    bar = st.progress(0.0, text="Reading analyses from RMS...")
    items, err = rd.list_analyses(filter_text, max_rows=max_rows or None,
                                  progress=lambda n: bar.progress(min(0.95, n / max(max_rows or 20000, 1)), text=f"{n:,} analyses read"))
    bar.empty()
    if err and not items:
        st.error("Could not read the analyses. " + redact(err, conn.risk_key))
        return None
    if err:
        st.warning(f"Stopped early: {redact(err, conn.risk_key)}")
    df = analyses_frame(items)
    if "created" in df.columns:
        df = df.sort_values("created", ascending=False, na_position="last").reset_index(drop=True)
    ss["analyses_df"], ss["analyses_loaded"] = df, datetime.now().strftime("%d/%m/%Y %H:%M")
    return df


def analyses_loader(conn: Conn, key: str) -> Optional[pd.DataFrame]:
    """Shows the load / refresh controls and returns the cached analyses (or None)."""
    df = ss.get("analyses_df")
    c1, c2, c3 = st.columns([2.4, 1.4, 1.6])
    mx = c2.number_input("Max to read (0 = all)", min_value=0, value=0, step=1000, key=f"{key}_max")
    label = "Refresh analyses from RMS" if df is not None else "Load analyses from RMS"
    if c3.button(label, key=f"{key}_load", type="primary" if df is None else "secondary", **STRETCH):
        if need_key(conn, "risk"):
            df = load_analyses(conn, "", int(mx) or None)
    c1.caption(f"{len(df):,} analyses loaded {ss.get('analyses_loaded', '')}" if df is not None else "Not loaded yet.")   # after the load
    return df


def filter_text(df: pd.DataFrame, q: str) -> pd.DataFrame:
    q = (q or "").strip().lower()
    if not q or df is None or df.empty:
        return df
    hay = pd.Series("", index=df.index)
    for c in ("analysisId", "appAnalysisId", "analysisName", "exposureName", "peril", "username"):
        if c in df.columns:
            hay = hay + " " + df[c].astype(str).str.lower()
    return df[hay.str.contains(re.escape(q), na=False)]


def pick_analyses(conn: Conn, key: str, multi: bool = True, height: int = 300, allow_paste: bool = True) -> list:
    """Table to pick analyses from (plus an optional box of pasted IDs). -> list of analysis ID strings."""
    from ..analyses import parse_ids
    df = analyses_loader(conn, key)
    ids = []
    if df is not None and not df.empty:
        q = st.text_input("Search name, EDM, peril, user or ID", key=f"{key}_q", placeholder="e.g. Quote_1, EDM-A, Earthquake")
        view = filter_text(df, q)
        cols = [c for c in PICK_COLS if c in view.columns]
        st.caption(f"{len(view):,} shown. Select " + ("one or more rows." if multi else "one row."))
        ev = dataframe(view[cols], hide_index=True, on_select="rerun", selection_mode="multi-row" if multi else "single-row",
                          key=f"{key}_tbl", height=height, column_config=numeric_cfg(view), **STRETCH)
        rows = list(getattr(getattr(ev, "selection", None), "rows", []) or [])
        ids = [str(view.iloc[i]["analysisId"]) for i in rows if i < len(view)]
    if allow_paste:
        pasted = st.text_input("...or paste analysis IDs (long analysisId, or the short appAnalysisId)", key=f"{key}_paste",
                               placeholder="2889629, 2888000") if multi else ""
        known = ss.get("analyses_df")
        long_ids = set(known["analysisId"].astype(str)) if known is not None and "analysisId" in known else set()
        short = ({str(a): str(b) for a, b in zip(known["appAnalysisId"], known["analysisId"])}
                 if known is not None and "appAnalysisId" in known else {})
        for i in parse_ids(pasted):
            if i not in long_ids and i in short:                      # a short appAnalysisId: use the long id behind it
                i = short[i]
            if i not in ids:
                ids.append(i)
    return ids


# ---------------------------------------------------------------------------------------------- maps
CATEGORY_PALETTE = [[11, 37, 69, 210], [47, 109, 181, 210], [200, 67, 75, 210], [42, 157, 143, 210], [181, 101, 29, 210],
                    [109, 89, 122, 210], [138, 155, 181, 210], [224, 161, 0, 210]]


def category_colors(values) -> dict:
    """Stable colour per category value (largest groups get the first colours)."""
    order = pd.Series(list(values)).astype(str).value_counts().index.tolist()
    return {v: CATEGORY_PALETTE[i % len(CATEGORY_PALETTE)] for i, v in enumerate(order)}


def _zoom_for(lat: pd.Series, lon: pd.Series) -> float:
    span = max(float(lat.max() - lat.min()), float(lon.max() - lon.min()), 0.0)
    for limit, z in ((40, 3), (15, 4), (6, 5.5), (2.5, 7), (0.8, 8.5), (0.25, 10), (0.05, 12)):
        if span > limit:
            return z
    return 13


def show_map(df: pd.DataFrame, lat: str, lon: str, color_col: str = "fill_color", radius_col: Optional[str] = None,
             tooltip: str = "", tooltip_cols: Optional[list] = None, height: int = 460) -> int:
    """Scatter map of the rows that have usable coordinates. df needs a column of [r, g, b, a] colours. -> points drawn.
    Only the columns named in tooltip_cols are sent to the browser (as text)."""
    import pydeck as pdk
    d = df.copy()
    d["_lat"] = pd.to_numeric(d[lat], errors="coerce")
    d["_lon"] = pd.to_numeric(d[lon], errors="coerce")
    d = d.dropna(subset=["_lat", "_lon"])
    d = d[(d["_lat"].abs() <= 90) & (d["_lon"].abs() <= 180) & ((d["_lat"].abs() > 1e-4) | (d["_lon"].abs() > 1e-4))]
    if d.empty:
        st.info("No rows have valid coordinates to plot.")
        return 0
    keep = d[["_lat", "_lon", color_col]].copy()
    for c in (tooltip_cols or []):
        if c in d.columns:
            keep[c] = d[c].astype(str).map(_html.escape)       # the tooltip is HTML: never pass data through raw
    if radius_col:
        vals = pd.to_numeric(d[radius_col], errors="coerce").fillna(0).clip(lower=0)
        keep["_r"] = 400 + 4000 * (vals / (float(vals.max()) or 1.0)) ** 0.5
        radius_kw = {"get_radius": "_r", "radius_min_pixels": 4, "radius_max_pixels": 28}
    else:
        radius_kw = {"get_radius": 250, "radius_min_pixels": 6, "radius_max_pixels": 18}
    layer = pdk.Layer("ScatterplotLayer", data=keep, get_position="[_lon, _lat]", get_fill_color=color_col, pickable=True,
                      stroked=True, get_line_color=[255, 255, 255], line_width_min_pixels=1, **radius_kw)
    view = pdk.ViewState(latitude=float(d["_lat"].mean()), longitude=float(d["_lon"].mean()), zoom=_zoom_for(d["_lat"], d["_lon"]), pitch=0)
    deck = pdk.Deck(layers=[layer], initial_view_state=view, map_provider="carto", map_style="light", height=height,
                    tooltip={"html": tooltip, "style": {"backgroundColor": "#14304D", "color": "white"}} if tooltip else None)
    st.pydeck_chart(deck)
    return len(d)
