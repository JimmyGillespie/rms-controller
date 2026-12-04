"""6 - AAL and location information: one row per location, one AAL column per peril (and fire following / storm surge) and perspective, a Total AAL,
loss rates, and a check of each analysis against RMS's own AAL. The map is optional."""
from __future__ import annotations

import time

import pandas as pd
import streamlit as st

from .. import exports
from ..config import PERSPECTIVE_CODES
from ..locaal import (DEFAULT_TOLERANCE_PCT, RATE_UNITS, add_loss_rates, add_total_aal, aal_columns, column_totals, diagnose_location_aal, location_aal_by_peril,
                      tie_out_frame, tie_out_summary, zero_fill_aal)
from ..riskdata import JOIN_CHOICES
from . import common as C

ss = st.session_state
XLSX_MAX_ROWS = 50_000          # Excel files of more rows are slow to build; CSV always has everything
JOIN_OPTIONS = {"Location ID (RMS's own ID)": "id", "Location Number (from your location file)": "number"}
UNIT_OPTIONS = {RATE_UNITS[k][2]: k for k in ("pct", "permille", "ratio")}


def _fmt(df: pd.DataFrame, money=(), pct=()) -> pd.DataFrame:
    """A copy of a table for the screen: money with thousands separators, percentages with a sign. (The downloads keep the numbers.)"""
    out = df.copy()
    for c in money:
        if c in out.columns:
            out[c] = out[c].map(lambda v: "" if v is None or v != v else f"{v:,.0f}")
    for c in pct:
        if c in out.columns:
            out[c] = out[c].map(lambda v: "" if v is None or v != v else f"{v:+.2f}%")
    return out


def render(conn: C.Conn) -> None:
    C.title("AAL and location information", "Pick analyses; get every location with its address, TIV and the AAL for each peril side by side.")
    ids = C.pick_analyses(conn, "la")
    a, b, c, d, e = st.columns([1.1, 1.2, 1.7, 2.1, 1.6])
    persps = a.multiselect("Perspectives", PERSPECTIVE_CODES, default=["GR"], key="la_persp",
                           help="Each must have been saved by the analysis's output profile. One AAL column per peril, sub-peril and perspective.")
    max_rows = b.number_input("Locations per analysis (0 = all)", min_value=0, value=0, step=1000, key="la_rows",
                              help="Set a number to get just the largest AALs, quickly. The check against RMS needs every location, so it is skipped then.")
    join_label = c.selectbox("Join on", list(JOIN_OPTIONS), key="la_join",
                             help="How an AAL row is matched to its location in the EDM, and to the same location in other analyses (the FF and SS ones too).\n\n"
                                  "Location ID: RMS's own ID. Use this normally.\n\n"
                                  "Location Number: the number from your location file. Use it to line up analyses run on different EDMs or portfolios whose Location IDs "
                                  "differ. If RMS does not return the number on the AAL rows it is taken from the EDM. A row whose number differs from the EDM's number "
                                  "for the same ID is never guessed at - it is left unjoined and counted in the log.")
    join_on = JOIN_OPTIONS[join_label]
    details = d.checkbox("Add address, TIV and coordinates from the EDM", value=True, key="la_details",
                         help="Reads every location in the EDM, which is the slow part for a big EDM. Untick it for a quick AAL-only list (no TIV, so no loss rate).")
    refresh = e.checkbox("Re-read the EDM locations", value=False, key="la_refresh", disabled=not details,
                         help="The EDM's locations are kept for 10 minutes so a second run is quick. Tick this after the EDM has been changed (for example geocoded).")
    with st.expander("Total AAL, loss rate and the check against RMS"):
        x1, x2, x3 = st.columns(3)
        add_total = x1.checkbox("Add Total AAL (sum of the AAL columns)", value=True, key="la_total",
                                help="One 'Total AAL (GR)' column per perspective: the AAL columns of that perspective added up. Perspectives are never added together.")
        total_sub = x1.checkbox("Include fire following and storm surge in the total", value=True, key="la_total_sub", disabled=not add_total,
                                help="Tick if the FF and SS analyses are losses ON TOP of the main earthquake / windstorm analyses. Untick if the main analysis already "
                                     "contains them (for example a hurricane analysis that includes storm surge), so they are not counted twice. This tool cannot tell which "
                                     "is true for your analyses.")
        add_rate = x2.checkbox("Add loss rate (AAL / TIV)", value=True, key="la_rate", disabled=not details,
                               help="A loss-rate column for every AAL column, for ranking locations. Blank where the TIV is 0 or unknown. Needs the EDM details (TIV).")
        unit_label = x2.selectbox("Loss rate as", list(UNIT_OPTIONS), key="la_rate_unit", disabled=not (add_rate and details),
                                  help="% of TIV is the loss cost per $100 of insured value. The ranking is the same in every unit.")
        tie = x3.checkbox("Check each analysis against RMS's own AAL", value=True, key="la_tie",
                          help="Adds up each analysis's location AAL and compares it with the analysis-level AAL RMS reports for the same perspective (the 'Average annual loss' "
                               "on the results screen). One extra request per analysis, read at the same time as the locations.")
        tol = x3.number_input("Tolerance (%)", min_value=0.0, max_value=100.0, value=float(DEFAULT_TOLERANCE_PCT), step=0.1, key="la_tol", disabled=not tie,
                              help="How far apart the two figures may be before it is flagged as a gap.")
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
    test = g2.button("Test the first analysis (quick)", key="la_test", help="Runs each step on a small sample and says which one fails. For a Location Number join it also "
                                                                          "shows how the numbers look on each side.")
    if go and C.need_key(conn, "risk"):
        bar = st.progress(0.0, text="Starting...")
        t0 = time.time()
        df, log = location_aal_by_peril(conn.risk(), [{"analysis_id": i, "perspectives": persps} for i in ids],
                                        progress=lambda f, t: bar.progress(min(max(f, 0.0), 1.0), text=t),
                                        max_rows=int(max_rows) or None, with_details=bool(details), refresh_locations=bool(refresh), join_on=join_on,
                                        check_totals=bool(tie), tolerance_pct=float(tol))
        bar.empty()
        df, zero_filled = zero_fill_aal(df)                                  # blank AAL -> 0, before any totals or rates are built
        made, rates = {}, []
        if add_total:
            df, made = add_total_aal(df, include_sub=bool(total_sub))
        unit = UNIT_OPTIONS[unit_label]
        if add_rate and details:
            df, rates = add_loss_rates(df, unit)
        totals = column_totals(df, made)
        ties = tie_out_frame(log) if tie else pd.DataFrame()
        stamp = exports.stamp()
        files = {f"location_aal_{stamp}.csv": exports.csv_bytes(df), f"location_aal_log_{stamp}.csv": exports.csv_bytes(log)}
        if len(df) <= XLSX_MAX_ROWS:
            files[f"location_aal_{stamp}.xlsx"] = exports.xlsx_bytes({"Location AAL by Peril": df, "Totals": totals, "Tie-out": ties if not ties.empty else None, "Log": log})
        ss["la_result"] = {"df": df, "log": log, "totals": totals, "ties": ties, "tie_on": bool(tie), "tol": float(tol), "made": made, "rates": rates, "rate_unit": unit,
                           "ids": ids, "persps": persps, "seconds": round(time.time() - t0, 1), "files": files, "zero_filled": zero_filled,
                           "join": JOIN_CHOICES[join_on], "top_n": int(max_rows) or 0, "rate_wanted": bool(add_rate), "details": bool(details)}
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
    peril_cols, map_cols = aal_columns(df), aal_columns(df, include_total=True)
    split_cols = [c for c in peril_cols if " FF AAL (" in c or " SS AAL (" in c]
    bad = log[~log["Status"].astype(str).str.startswith("OK")] if not log.empty else log
    no_detail = (not df.empty) and df["Street Address"].eq("").all() and df["TIV"].eq("").all() if "TIV" in df else False
    summ = tie_out_summary(log) if res.get("tie_on") else None
    if summ is None:
        tie_kpi = ("Tie-out", "off", "not requested", "#8A94A6")
    elif summ["checked"] == 0:
        tie_kpi = ("Tie-out", "none", "nothing could be checked", "#B7791F")
    else:
        tie_kpi = ("Tie-out", f"{summ['ties']} of {summ['checked']}", "tie to RMS" if not summ["gaps"] else f"tie to RMS, {summ['gaps']} gap(s)",
                   "#2E7D5B" if not summ["gaps"] else "#B23A48")
    C.kpis([("Locations", f"{len(df):,}", "rows", "#14304D"), ("AAL columns", f"{len(peril_cols):,}", "peril, sub-peril x perspective", "#1F4A75"), tie_kpi,
            ("Problems", f"{len(bad):,}", "see the log below", "#B23A48" if len(bad) else "#2E7D5B"), ("Time", f"{res['seconds']:.0f} s", "this run", "#8A94A6")])
    st.caption(f"Joined on **{res.get('join', 'Location ID')}**.")
    if split_cols:
        st.caption("Fire following (FF) and storm surge (SS) are separate columns: " + ", ".join(f"`{c}`" for c in split_cols) + ". Whether they overlap the main column "
                   "depends on how the analyses were set up (for example, if your main hurricane analysis already includes storm surge, adding SS counts surge twice). "
                   "The Total AAL has a tick to include or leave them out.")
    if res.get("made"):
        sub_in = any(" FF AAL (" in c or " SS AAL (" in c for cols in res["made"].values() for c in cols)
        st.caption("Total AAL = the AAL columns of that perspective added up" + (", fire following and storm surge included." if sub_in else
                                                                              (", fire following and storm surge left out." if split_cols else ".")))
    if res.get("rates"):
        st.caption(f"Loss rate = AAL / TIV in {RATE_UNITS[res['rate_unit']][2]}, blank where the TIV is 0 or unknown. Sort a column on the screen to rank the locations.")
    elif res.get("rate_wanted") and not res.get("details"):
        st.caption("No loss rate: it needs the EDM details (TIV), which were not read.")
    from_edm, conflicts = int(log.get("Numbers from EDM", pd.Series([0])).fillna(0).sum()), int(log.get("Number conflicts", pd.Series([0])).fillna(0).sum())
    if from_edm:
        st.caption(f"RMS did not return a Location Number on {from_edm:,} AAL row(s), so those numbers were taken from the EDM by Location ID.")
    if conflicts:
        st.warning(f"{conflicts:,} AAL row(s) have a Location Number that differs from the EDM's number for the same Location ID, so their details were not attached. "
                   "The log shows a few numbers from each side; if they are the same numbers written differently, use the Location ID join.")
    if int(log.get("Overwritten cells", pd.Series([0])).fillna(0).sum()):
        st.warning("Two analyses were written to the same column, and where they overlap the later one replaced the earlier. The log says which (Overwritten cells).")
    if len(bad):
        st.warning("Some analyses were skipped or returned no location AAL. The log says why.")
    elif no_detail:
        st.warning("Rows came back without address details - see the log.")
    if log["Status"].astype(str).str.contains("not split out").any():
        st.warning("A portfolio named FF or SS was not split out because its peril does not fit (see 'Sub-peril:' in the log Status).")
    if res.get("zero_filled"):
        st.caption(f"{res['zero_filled']:,} blank AAL value(s) were set to 0: the location had no AAL row for that peril or perspective.")
    ties = res.get("ties")
    if summ is not None and ties is not None and not ties.empty:
        for _i, r in ties[ties["Tie-out"] == "GAP"].iterrows():
            pct = "" if r["Difference %"] is None or r["Difference %"] != r["Difference %"] else f", {r['Difference %']:+.2f}%"
            st.warning(f"Tie-out gap - {r['Analysis Name']} ({r['Column']}): the locations add up to {r['AAL sum (locations)']:,.0f} but RMS's analysis AAL is "
                       f"{r['RMS analysis AAL']:,.0f} (difference {r['Difference']:+,.0f}{pct}).")
        if summ["gaps"]:
            st.caption(f"A gap is a flag to look at, not proof of an error. Possible reasons (this tool cannot tell which): locations missing from the output, policy-level terms "
                       f"that RMS does not allocate to locations (more likely in a gross perspective), or a different event set or currency. The tolerance is {res['tol']:g}%.")
        if summ["not_checked"]:
            st.caption(f"{summ['not_checked']} analysis(es) could not be checked - the reason is in the Tie-out table.")
        with st.expander("Tie-out against RMS's own AAL", expanded=bool(summ["gaps"])):
            C.dataframe(_fmt(ties, money=("AAL sum (locations)", "RMS analysis AAL", "Difference"), pct=("Difference %",)), hide_index=True, **C.STRETCH)
            st.caption("Each row compares one analysis's location AAL, added up, with RMS's analysis-level AAL for the same perspective. The Excel file has this table on its Tie-out sheet.")
    with st.expander("Log - one row per analysis and perspective", expanded=bool(len(bad))):
        C.dataframe(log, hide_index=True, **C.STRETCH)
    if df.empty:
        return
    totals = res.get("totals")
    if totals is not None and not totals.empty:
        with st.expander("Totals by column"):
            C.dataframe(_fmt(totals, money=("Total AAL", "Largest location AAL")), hide_index=True, **C.STRETCH)
            st.caption("Each total is the sum of that column over the locations listed." + (f" Only the largest {res['top_n']:,} locations per analysis were read, so these totals are "
                                                                                         "partial." if res.get("top_n") else "") + " The Excel file has this table on its Totals sheet.")
    if map_cols and st.checkbox("Show a map of the locations", value=False, key="la_show_map",
                                help="Off by default: the map sends every location to your browser, which slows a big result."):
        size_by = st.selectbox("Size the map by", map_cols, key="la_map_col")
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
    C.downloads("Location AAL", f"{len(df)}_locations", res["files"], {"analyses": res["ids"], "perspectives": res["persps"], "locations": len(df), "join": res.get("join"),
                                                                       "tie_out": summ}, key="la_dl")

