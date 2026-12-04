
"""6 - AAL and location information: one row per location, one AAL column per peril (and fire following / storm surge) and perspective. The map is optional."""
from __future__ import annotations

import time

import pandas as pd
import streamlit as st

from .. import exports
from ..config import PERSPECTIVE_CODES
from ..locaal import column_totals, location_aal_by_peril
from ..riskdata import JOIN_CHOICES, diagnose_location_aal
from . import common as C

ss = st.session_state
XLSX_MAX_ROWS = 50_000          # Excel files of more rows are slow to build; CSV always has everything
JOIN_OPTIONS = {"Location ID (RMS's own ID)": "id", "Location Number (from your location file)": "number"}


def zero_fill_aal(df: pd.DataFrame) -> tuple:
    """Blank AAL values -> 0. A blank means RMS returned no AAL row for that location in that peril / perspective, i.e. no loss.
    A column with NO values at all is left alone (it would be a column of invented zeros). -> (df, number of cells filled)."""
    filled = 0
    for c in [c for c in df.columns if " AAL (" in c]:
        s = pd.to_numeric(df[c], errors="coerce")
        if s.notna().any():
            filled += int(s.isna().sum())
            df[c] = s.fillna(0.0)
    return df, filled


def render(conn: C.Conn) -> None:
    C.title("AAL and location information", "Pick analyses; get every location with its address, TIV and the AAL for each peril side by side.")
    ids = C.pick_analyses(conn, "la")
    a, b, c, d, e = st.columns([1.1, 1.2, 1.7, 2.1, 1.6])
    persps = a.multiselect("Perspectives", PERSPECTIVE_CODES, default=["GR"], key="la_persp",
                           help="Each must have been saved by the analysis's output profile. One AAL column per peril, sub-peril and perspective.")
    max_rows = b.number_input("Locations per analysis (0 = all)", min_value=0, value=0, step=1000, key="la_rows",
                              help="Set a number to get just the largest AALs, quickly.")
    join_label = c.selectbox("Join on", list(JOIN_OPTIONS), key="la_join",
                             help="How an AAL row is matched to its location in the EDM, and to the same location in other analyses (the FF and SS ones too).\n\n"
                                  "Location ID: RMS's own ID. Use this normally.\n\n"
                                  "Location Number: the number from your location file. Use it when the analyses were run on a COPY of the EDM or on portfolios "
                                  "whose Location IDs differ (so the FF / SS columns would otherwise land on separate rows). A number used more than once is "
                                  "never guessed at - those rows are kept apart and counted in the log.")
    join_on = JOIN_OPTIONS[join_label]
    details = d.checkbox("Add address, TIV and coordinates from the EDM", value=True, key="la_details",
                         help="Reads every location in the EDM, which is the slow part for a big EDM. Untick it for a quick AAL-only list.")
    refresh = e.checkbox("Re-read the EDM locations", value=False, key="la_refresh", disabled=not details,
                         help="The EDM's locations are kept for 10 minutes so a second run is quick. Tick this after the EDM has been changed (for example geocoded).")
    if not ids:
        st.info("Select one or more analyses above.")
        _show_results()
        return
    if not persps:
        st.info("Choose at least one perspective.")
        return
    st.caption(f"{len(ids)} analysis(es) x {len(persps)} perspective(s). Grouped (All Perils) analyses have no location-level results and are skipped. "
               "Fire following (FF) and storm surge (SS) analyses get their own columns.")
    g1, g2, _ = st.columns([1.3, 1.6, 4])
    go = g1.button("Get AAL and location info", type="primary", key="la_go")
    test = g2.button("Test the first analysis (quick)", key="la_test", help="Runs each step on a small sample and says which one fails.")
    if go and C.need_key(conn, "risk"):
        bar = st.progress(0.0, text="Starting...")
        t0 = time.time()
        df, log = location_aal_by_peril(conn.risk(), [{"analysis_id": i, "perspectives": persps} for i in ids],
                                        progress=lambda f, t: bar.progress(min(max(f, 0.0), 1.0), text=t),
                                        max_rows=int(max_rows) or None, with_details=bool(details), refresh_locations=bool(refresh), join_on=join_on)
        bar.empty()
        df, zero_filled = zero_fill_aal(df)                                  # blank AAL -> 0, before any file is built
        totals = column_totals(df)
        stamp = exports.stamp()
        files = {f"location_aal_{stamp}.csv": exports.csv_bytes(df), f"location_aal_log_{stamp}.csv": exports.csv_bytes(log)}
        if len(df) <= XLSX_MAX_ROWS:
            files[f"location_aal_{stamp}.xlsx"] = exports.xlsx_bytes({"Location AAL by Peril": df, "Totals": totals, "Log": log})
        ss["la_result"] = {"df": df, "log": log, "totals": totals, "ids": ids, "persps": persps, "seconds": round(time.time() - t0, 1), "files": files,
                           "zero_filled": zero_filled, "join": JOIN_CHOICES[join_on], "top_n": int(max_rows) or 0}
    if test and C.need_key(conn, "risk"):
        with st.spinner("Testing..."):
            ss["la_diag"] = diagnose_location_aal(conn.risk(), ids[0], persps[0], join_on)
    if ss.get("la_diag"):
        C.section("Test of the first analysis")
        for s_ in ss["la_diag"]:
            st.markdown(f"{':green[OK]' if s_['OK'] else ':red[Failed]'} **{s_['Step']}** - {s_['Detail']}")
    _show_results()


def _show_results() -> None:
    res = ss.get("la_result")
    if not res:
        return
    df, log = res["df"], res["log"]
    C.section("Result")
    aal_cols = [c for c in df.columns if " AAL (" in c]
    split_cols = [c for c in aal_cols if " FF AAL (" in c or " SS AAL (" in c]
    bad = log[~log["Status"].astype(str).str.startswith("OK")] if not log.empty else log
    no_detail = (not df.empty) and df["Street Address"].eq("").all() and df["TIV"].eq("").all() if "TIV" in df else False
    C.kpis([("Locations", f"{len(df):,}", "rows", "#14304D"), ("AAL columns", f"{len(aal_cols):,}", "peril, sub-peril x perspective", "#1F4A75"),
            ("Problems", f"{len(bad):,}", "see the log below", "#B23A48" if len(bad) else "#2E7D5B"), ("Time", f"{res['seconds']:.0f} s", "this run", "#8A94A6")])
    st.caption(f"Joined on **{res.get('join', 'Location ID')}**.")
    if split_cols:
        st.caption("Fire following (FF) and storm surge (SS) are separate columns: " + ", ".join(f"`{c}`" for c in split_cols) +
                   ". They are parts of the earthquake / windstorm loss, so do not add them to the main column (the hurricane analysis already includes surge).")
    if len(bad):
        st.warning("Some analyses were skipped or returned no location AAL. The log says why.")
    elif no_detail:
        st.warning("Rows came back without address details - see the log.")
    if "Sub-peril" in log.columns and "Status" in log.columns and log["Status"].astype(str).str.contains("not split out").any():
        st.warning("A portfolio named FF or SS was not split out because its peril does not fit (see 'Sub-peril:' in the log Status).")
    if res.get("zero_filled"):
        st.caption(f"{res['zero_filled']:,} blank AAL value(s) were set to 0: the location had no AAL row for that peril or perspective.")
    with st.expander("Log - one row per analysis and perspective", expanded=bool(len(bad))):
        C.dataframe(log, hide_index=True, **C.STRETCH)
    if df.empty:
        return
    totals = res.get("totals")
    if totals is not None and not totals.empty:
        with st.expander("Totals by column (to check against the results screen)"):
            C.dataframe(totals, hide_index=True, column_config={"Total AAL": st.column_config.NumberColumn(format="%,.0f"),
                                                                "Largest location AAL": st.column_config.NumberColumn(format="%,.0f")}, **C.STRETCH)
            st.caption("Each total is the sum of that column over the locations listed. Fire following (FF) and storm surge (SS) are parts of the earthquake / windstorm "
                       "loss, so they are not added to the main column." + (f" Only the largest {res['top_n']:,} locations per analysis were read, so these totals are partial."
                                                                          if res.get("top_n") else "") +
                       " The Excel file has this table on its Totals sheet.")
    if aal_cols and st.checkbox("Show a map of the locations", value=False, key="la_show_map",
                                help="Off by default: the map sends every location to your browser, which slows a big result."):
        size_by = st.selectbox("Size the map by", aal_cols, key="la_map_col")
        m = df.copy()
        vals = pd.to_numeric(m[size_by], errors="coerce").fillna(0)
        top = float(vals.max() or 1)
        m["fill_color"] = [[200, 67, 75, 210] if v / top >= 0.5 else [224, 161, 0, 210] if v / top >= 0.15 else [47, 109, 181, 210] for v in vals]
        m["tip_name"] = m["Location Name"].astype(str) + " " + m["Street Address"].astype(str)
        C.show_map(m, "Latitude", "Longitude", radius_col=size_by, tooltip="<b>{tip_name}</b><br/>" + size_by + ": {" + size_by + "}",
                   tooltip_cols=["tip_name", size_by], height=380)
    C.dataframe(df, hide_index=True, height=360, **C.STRETCH)
    if len(df) > XLSX_MAX_ROWS:
        st.caption(f"Excel is skipped above {XLSX_MAX_ROWS:,} rows (it is slow to build); the CSV has every row.")
    C.downloads("Location AAL", f"{len(df)}_locations", res["files"], {"analyses": res["ids"], "perspectives": res["persps"], "locations": len(df), "join": res.get("join")},
                key="la_dl")
