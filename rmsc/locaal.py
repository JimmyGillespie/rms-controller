"""AAL by location, with fire following (FF) and storm surge (SS) as their own columns.

Why: an analysis run on a '..._FF' portfolio is an EARTHQUAKE analysis (fire following only) and one run on a '..._SS' portfolio is a WINDSTORM analysis
(storm surge only). RMS gives them the same peril as the main analysis, so a column named only after the peril ('Earthquake AAL (GR)') was written twice and
the second analysis overwrote the first. Now:

    Earthquake AAL (GR)       the main earthquake analysis          Windstorm AAL (GR)       the main hurricane analysis (wind + surge)
    Earthquake FF AAL (GR)    fire following only                   Windstorm SS AAL (GR)    storm surge only

FF and SS are parts of the main peril's loss, not extra perils: do NOT add them to the main column (the hurricane analysis already includes surge).

How the sub-peril is recognised (first match wins, and it must fit the peril: FF only on earthquake, SS only on windstorm):
    1. the model profile the analysis ran with     '..._EQFF' -> FF       '..._WS_SurgeOnly' -> SS
    2. the portfolio name                          'Property_FF', 'Property: PORTFOLIO: SS' (the last word)
    3. the analysis name                           'AffordableHomes_202606: PORTFOLIO: FF'
A portfolio called FF or SS whose peril does not fit (for example flood) is NOT split; the log says so.

Portfolio name: every row carries the Portfolio Name next to the Portfolio ID. The name is the one RMS gives the analysis; where RMS leaves it blank it is looked up
once per EDM from the EDM's portfolio list (by portfolio ID). The same name is what the FF / SS rule reads. When several analyses of different portfolios meet on one
row (the main, FF and SS ones), the row shows the MAIN analysis's portfolio, whatever order the analyses were picked in.

This is the function riskdata.location_aal_by_peril with that change (everything else - the join on Location ID or Location Number, the parallel reads, the
EDM-location cache - is as before). The screen uses this one; riskdata.py is unchanged.
"""
from __future__ import annotations

import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Optional

import pandas as pd

from . import perils as P
from .config import LOCATION_PAGE, WORKERS
from .riskdata import DETAIL_FIELDS, JOIN_CHOICES, LOCATION_FIXED, NUMBER_AT, g, gobj

# the fixed columns, with Portfolio Name right after Portfolio ID
LOCATION_COLUMNS = [c for col in LOCATION_FIXED for c in ([col, "Portfolio Name"] if col == "Portfolio ID" else [col])]
SUBPERILS = {"FF": "Fire following", "SS": "Storm surge"}
APPLIES_TO = {"FF": "EQ", "SS": "WS"}                       # the main peril each sub-peril belongs to
RANK = {"": 0, "FF": 1, "SS": 2}                              # in a column list the main peril comes first, then its sub-peril


def _last_word_tag(text: str, alone: bool = False) -> str:
    """'Property_FF' / 'Aff_2026: PORTFOLIO: SS' / 'Property SS' -> 'FF' / 'SS': the last word only, and only when there is a word before it.
    alone=True (a portfolio name) also accepts a name that is just 'FF' or 'SS'."""
    parts = [p for p in re.split(r"[\s_:\-]+", (text or "").strip()) if p]
    last = parts[-1].upper() if (len(parts) > 1 or (alone and parts)) else ""
    return last if last in SUBPERILS else ""


def _profile_tag(profile_name: str) -> str:
    p = (profile_name or "").upper()
    if "EQFF" in p.replace("_", ""):
        return "FF"
    if "SURGEONLY" in p.replace("_", "").replace(" ", ""):
        return "SS"
    return ""


def main_peril_code(meta: dict) -> str:
    """EQ / WS / FL ... for an analysis (from its peril text, then its peril code)."""
    code = P.code_from_text(g(meta, "peril"))
    return code if code and code != "ALL" else P.normalise_code(g(meta, "perilCode"))


def sub_peril(meta: dict, portfolio_name: Optional[str] = None) -> tuple:
    """-> (tag, how, note). tag is 'FF', 'SS' or '' (not a sub-peril analysis); how says where it was read from; note explains anything odd.
    portfolio_name: the portfolio's name when RMS left it off the analysis (looked up from the EDM); None = use the analysis's own."""
    main = main_peril_code(meta)
    pname = g(meta, "exposureResourceName") if portfolio_name is None else portfolio_name
    found = [("model profile", _profile_tag(g(gobj(meta, "modelProfile"), "name"))), ("portfolio name", _last_word_tag(pname, alone=True)),
             ("analysis name", _last_word_tag(g(meta, "analysisName")))]
    found = [(how, tag) for how, tag in found if tag]
    if not found:
        return "", "", ""
    how, tag = found[0]
    if APPLIES_TO[tag] != main:
        return "", "", (f"named / profiled as {SUBPERILS[tag]} ({tag}) but the peril is '{g(meta, 'peril') or main or 'unknown'}', not " +
                        ("earthquake" if tag == "FF" else "windstorm") + " - not split out")
    clash = next(((h, t) for h, t in found[1:] if t != tag), None)
    return tag, how, (f"the {clash[0]} says {clash[1]} but the {how} says {tag}; used the {how}" if clash else "")


def column_label(peril: str, tag: str, persp: str) -> str:
    """'Earthquake AAL (GR)' / 'Earthquake FF AAL (GR)'. Every AAL column still contains ' AAL (' (the zero-fill, the map and the totals look for that)."""
    return f"{peril} {tag} AAL ({persp})" if tag else f"{peril} AAL ({persp})"


def order_columns(cols: list) -> list:
    """cols = [(peril, tag, persp, label)] in the order they were met -> labels: perils in the order first met, main before its FF / SS, perspectives in the
    order first met."""
    perils, persps = {}, {}
    for peril, _t, persp, _l in cols:
        perils.setdefault(peril, len(perils))
        persps.setdefault(persp, len(persps))
    return [label for _p, _t, _s, label in sorted(cols, key=lambda c: (perils[c[0]], RANK[c[1]], persps[c[2]]))]


def portfolio_names(rd, edm_id) -> tuple:
    """{portfolio id: name} for one EDM, from its portfolio list. -> (dict, error text). Never raises."""
    try:
        items, err = rd.paged(f"{rd.base}/exposures/{edm_id}/portfolios", 100)
    except Exception as exc:                                                       # noqa: BLE001
        return {}, f"{type(exc).__name__}: {exc}"[:200]
    out = {}
    for it in items or []:
        pid, name = g(it, "portfolioId") or g(it, "id"), g(it, "portfolioName") or g(it, "name")
        if pid and name:
            out[pid] = name
    return out, ("" if out or not err else err)


def portfolio_of(meta: dict, edm_id, names_cache: dict, rd) -> tuple:
    """The analysis's portfolio name. -> (name, where it came from: 'analysis' / 'EDM portfolio list' / ''), note).
    The EDM's portfolio list is read at most once per EDM, and only when RMS left the name off the analysis."""
    given = g(meta, "exposureResourceName").strip()
    if given:
        return given, "analysis", ""
    if g(meta, "exposureResourceType").upper() == "ACCOUNT":
        return "", "", "the analysis is on an account, not a portfolio, so there is no portfolio name"
    pid = g(meta, "exposureResourceId")
    if not (edm_id and pid):
        return "", "", "no portfolio ID on the analysis"
    if edm_id not in names_cache:
        names_cache[edm_id] = portfolio_names(rd, edm_id)
    names, err = names_cache[edm_id]
    if pid in names:
        return names[pid], "EDM portfolio list", ""
    return "", "", (f"portfolio {pid} was not found in the EDM's portfolio list" if not err else f"the EDM's portfolio list could not be read ({err[:100]})")


_COL = re.compile(r"^(?P<peril>.+?)(?: (?P<tag>FF|SS))? AAL \((?P<persp>[^)]+)\)$")


def column_totals(df: pd.DataFrame) -> pd.DataFrame:
    """One row per AAL column: peril, sub-peril, perspective, how many locations, how many have a loss, and the total AAL. FF and SS are parts of the main
    peril's loss, so their totals are NOT added to it (nothing here adds columns together)."""
    rows = []
    for c in df.columns:
        m = _COL.match(str(c))
        if not m:
            continue
        v = pd.to_numeric(df[c], errors="coerce")
        rows.append({"Column": c, "Peril": m.group("peril"), "Sub-peril": SUBPERILS.get(m.group("tag") or "", ""), "Perspective": m.group("persp"), "Locations": int(len(v)),
                     "With a loss": int((v > 0).sum()), "Total AAL": float(v.sum()), "Largest location AAL": float(v.max()) if v.notna().any() else 0.0})
    return pd.DataFrame(rows, columns=["Column", "Peril", "Sub-peril", "Perspective", "Locations", "With a loss", "Total AAL", "Largest location AAL"])


def location_aal_by_peril(rd, requests_: list, progress: Optional[Callable[[float, str], None]] = None, max_rows: Optional[int] = None,
                          with_details: bool = True, refresh_locations: bool = False, join_on: str = "id") -> tuple:
    """One row per location, one AAL column per peril, sub-peril and perspective, with address / TIV from the EDM.
    requests_ = [{'analysis_id': '123', 'perspectives': ['GR', 'GU']}]. The AAL pages of every perspective and the EDM's locations are read AT THE SAME TIME;
    an EDM is read once however many analyses use it.

    join_on = 'id'     the AAL row is matched to the EDM location (and to the same location in other analyses - the FF and SS ones too) by RMS's Location ID;
              'number' ... by the Location Number instead. Use it when the analyses were run on a COPY of the EDM or on portfolios whose Location IDs differ
                       but whose numbers are the same. A Location Number is only unique inside one account, so a number that appears more than once is never
                       guessed at: those rows are kept apart (by Location ID) and counted in the log.
    -> (DataFrame, log DataFrame - one row per analysis and perspective, with its sub-peril)."""
    by_number = join_on == "number"
    join_label = JOIN_CHOICES["number" if by_number else "id"]
    out_rows, cols_seen, log, edm_cache, detail_futs, num_index, pname_cache = {}, [], [], {}, {}, {}, {}
    n = len(requests_)
    pool = ThreadPoolExecutor(max_workers=4)
    live = {"i": 0, "text": "", "inner": 0.0}

    def push():                                    # MAIN thread only: the screen's progress bar must never be touched from a worker thread
        if progress:
            progress(min(0.99, (live["i"] + live["inner"]) / max(n, 1)), live["text"])

    def say(i, text, inner=0.0):
        live.update(i=i, text=text, inner=inner)
        push()

    def tick(text, inner):                         # worker threads: just record, the main thread draws it
        live.update(text=text, inner=inner)

    def wait(fut):
        while not fut.done():
            push()
            time.sleep(0.1)
        return fut.result()

    def numbers_of(edm_id, lmap):
        """{Location Number: [location ids]} for one EDM (built once)."""
        idx = num_index.get(edm_id)
        if idx is None:
            idx = {}
            for lid, det in lmap.items():
                num = det[NUMBER_AT]
                if num != "":
                    idx.setdefault(num, []).append(lid)
            num_index[edm_id] = idx
        return idx

    try:
        for idx_, rq in enumerate(requests_):
            aid_in, persps = str(rq["analysis_id"]).strip(), rq.get("perspectives") or ["GR"]
            t0 = time.time()

            def note(persp, status, rows=0, matched=0, **extra):
                log.append({"Analysis ID": aid_in, "Perspective": persp, "Status": status, "AAL rows": rows, "Matched to location": matched,
                            "Join": join_label, **extra, "Seconds": round(time.time() - t0, 1)})

            say(idx_, f"Analysis {aid_in}: reading it")
            meta, why = rd.get_meta_ex(aid_in)
            if not meta:
                for p in persps:
                    note(p, "NOT FOUND - " + why)
                continue
            aid = g(meta, "analysisId") or aid_in
            peril, engine, status = g(meta, "peril") or f"Peril {aid}", g(meta, "engineType"), g(meta, "analysisStatus")
            tag, how, sub_note = sub_peril(meta)                       # (again below, once the portfolio name is known)
            base = {"Analysis Name": g(meta, "analysisName"), "Peril": peril, "Sub-peril": SUBPERILS.get(tag, ""), "EDM Name": g(meta, "exposureName")}
            if g(meta, "isGroup").lower() == "true" or "group" in engine.lower():
                for p in persps:
                    note(p, "SKIPPED - grouped analysis has no location-level results; use the underlying analyses", **base)
                continue
            if status and status.lower() != "analyzed":
                for p in persps:
                    note(p, f"SKIPPED - analysisStatus = {status}", **base)
                continue
            edm_id, edm_how = rd.resolve_edm(meta, edm_cache)
            pname, pname_from, pname_note = portfolio_of(meta, edm_id, pname_cache, rd)
            if pname_from == "EDM portfolio list":                      # the name RMS left off the analysis can still say FF / SS
                tag, how, sub_note = sub_peril(meta, pname)
                base["Sub-peril"] = SUBPERILS.get(tag, "")
            pinfo = {"Portfolio ID": g(meta, "exposureResourceId"), "Portfolio Name": pname, "Portfolio name from": pname_from}
            if with_details and edm_id and edm_id not in detail_futs:
                detail_futs[edm_id] = pool.submit(rd.location_details, edm_id, None, lambda k, a=aid: tick(f"Analysis {a}: {k:,} EDM locations read", 0.5),
                                                  WORKERS, refresh_locations)
            futs = {p: pool.submit(rd.location_aal, aid, p, LOCATION_PAGE, max_rows,
                                   lambda k, a=aid, q=p: tick(f"Analysis {a} {q}: {k:,} AAL rows read", 0.3)) for p in persps}
            lmap, lerr = (None, "")
            if edm_id in detail_futs:
                lmap, lerr = wait(detail_futs[edm_id])
            currency = g(gobj(meta, "currency"), "currencyCode")
            for p in persps:
                items, err = wait(futs[p])
                col = column_label(peril, tag, p)
                if col not in [c[3] for c in cols_seen]:
                    cols_seen.append((peril, tag, p, col))
                counts = Counter(g(it, "locationNumber") for it in items) if by_number else None
                nidx = numbers_of(edm_id, lmap) if (by_number and lmap) else None
                matched = ambiguous = blank = 0
                for it in items:
                    lid, num = g(it, "locationId"), g(it, "locationNumber")
                    shared = by_number and num != "" and counts[num] == 1          # a number used once in this AAL result can identify a location
                    key = ("n", num) if shared else ("i", edm_id, lid)
                    row = out_rows.get(key)
                    if row is None:
                        row = dict.fromkeys(LOCATION_COLUMNS, "")
                        row.update({"EDM Name": g(meta, "exposureName"), "Portfolio ID": pinfo["Portfolio ID"], "Portfolio Name": pname, "Location ID": lid,
                                    "Location Name": g(it, "locationName"), "Location Number": num, "Currency": currency, "_sub": bool(tag)})
                        out_rows[key] = row
                    elif (row.get("_sub") and not tag) or (not row["Portfolio Name"] and pname):    # the MAIN analysis's portfolio is the row's portfolio, whatever
                        row.update({"Portfolio ID": pinfo["Portfolio ID"], "Portfolio Name": pname, "_sub": bool(tag)})     # order they were picked in; a name beats no name
                    det = None
                    if lmap:
                        if not by_number:
                            det = lmap.get(lid)
                        elif num == "":
                            blank += 1
                        elif counts[num] > 1 or len(nidx.get(num, ())) > 1:
                            ambiguous += 1
                        elif nidx.get(num):
                            det = lmap.get(nidx[num][0])
                    if det:
                        matched += 1
                        if not row.get("_matched"):
                            for k, v in zip(DETAIL_FIELDS, det):
                                if v not in ("", None):
                                    row[k] = v
                            row["_matched"] = True
                    row[col] = it.get("aal")
                if not items:
                    found = rd.probe_perspectives(aid)
                    has = [f"{k} ({v} sample row)" for k, v in found.items() if v and k != p]
                    msg = ("NO LOCATION AAL - " + (err or "0 rows") + (f". This analysis does have location AAL for: {', '.join(has)}" if has else
                                                                      ". No perspective has location AAL - the output profile did not save location-level results"))
                elif not edm_id:
                    msg = f"OK (AAL only) - EDM not found ({edm_how}); location details blank"
                elif not with_details:
                    msg = "OK (location details not requested)"
                elif lerr and not lmap:
                    msg = f"OK (AAL only) - the EDM's locations could not be read ({lerr[:120]}); location details blank"
                elif matched < len(items):
                    parts = []
                    if len(items) - matched - ambiguous - blank:
                        parts.append(f"{len(items) - matched - ambiguous - blank} AAL row(s) not found in the EDM location list")
                    if ambiguous:
                        parts.append(f"{ambiguous} row(s) have a Location Number used more than once, so they were not joined")
                    if blank:
                        parts.append(f"{blank} row(s) have no Location Number")
                    msg = "OK - " + "; ".join(parts)
                else:
                    msg = "OK"
                if sub_note:
                    msg += f" | Sub-peril: {sub_note}"
                if pname_note:
                    msg += f" | Portfolio name: {pname_note}"
                note(p, msg, len(items), matched, **base, **pinfo, EDM_ID=edm_id, **{"Sub-peril from": how, "Column": col, "Ambiguous (not joined)": ambiguous,
                     "EDM locations": rd.detail_sources.get(str(edm_id), "") if with_details else "not requested"})
    finally:
        pool.shutdown(wait=False)
    df = pd.DataFrame(list(out_rows.values()))
    if not df.empty:
        df = df.drop(columns=["_matched", "_sub"], errors="ignore")
        df = df[LOCATION_COLUMNS + [c for c in order_columns(cols_seen) if c in df.columns]]
    else:
        df = pd.DataFrame(columns=LOCATION_COLUMNS + order_columns(cols_seen))
    if progress:
        progress(1.0, "Done")
    return df, pd.DataFrame(log)
