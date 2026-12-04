"""AAL by location: fire following (FF) and storm surge (SS) as their own columns, Portfolio Name, Total AAL, loss rate, and a tie-out to RMS.

FF / SS.  An analysis run on a '..._FF' portfolio is an EARTHQUAKE analysis (fire following only) and one run on a '..._SS' portfolio is a WINDSTORM analysis
(storm surge only). RMS gives them the same peril as the main analysis, so a column named only after the peril was written twice and the second analysis overwrote
the first. Now:

    Earthquake AAL (GR)       the main earthquake analysis          Windstorm AAL (GR)       the main hurricane analysis
    Earthquake FF AAL (GR)    fire following only                   Windstorm SS AAL (GR)    storm surge only

How the sub-peril is recognised (first match wins; FF only on earthquake, SS only on windstorm):
    1. the model profile the analysis ran with     '..._EQFF' -> FF       '..._WS_SurgeOnly' -> SS
    2. the portfolio name                          'Property_FF', 'FF'
    3. the analysis name                           'AffordableHomes_202606: PORTFOLIO: FF' (the last word)
A portfolio called FF or SS whose peril does not fit (for example flood) is NOT split; the log says so.

Portfolio Name sits next to Portfolio ID: the name RMS gives the analysis, or - where RMS leaves it blank - the name in the EDM's portfolio list (read once per EDM).
When analyses of different portfolios meet on one row (main, FF, SS) the row shows the MAIN analysis's portfolio.

JOINING ON LOCATION NUMBER.  Your macro always joins the location details by Location ID and uses the number only for display. This code does the same wherever it
is safe, and uses the number to line analyses up when the IDs differ:
    * the AAL row's Location Number is read without regard to case; numbers are compared ignoring spaces, case and a trailing '.0'
    * if the AAL row has NO number (RMS did not return one) it is taken from the EDM by Location ID - the AAL's IDs belong to the analysis's own EDM
    * the details are attached when the Location ID and Location Number AGREE, or when the number identifies exactly one location in the EDM
    * a row whose number DIFFERS from the EDM's number for the same ID is left unjoined and counted - never guessed at
    The log says how many of each, and - when nothing joined - shows a few numbers from each side so the difference can be seen.

TOTAL AAL, LOSS RATE, TIE-OUT.
    Total AAL (GR)            the sum of the AAL columns of that perspective (one column per perspective; perspectives are never added together)
    <peril> loss rate ... (GR) AAL / TIV for the location (blank where the TIV is 0 or unknown), in % of TIV (= per $100), per 1,000, or as a ratio
    tie-out                   each analysis's location AAL, added up, against RMS's own analysis-level AAL for the same perspective (the 'Average annual loss' on the
                              results screen). 'Ties' within the tolerance, 'GAP' outside it, or 'Not checked' with the reason (top-N read, no RMS figure ...).
                              A gap is a flag to look at, not proof of an error.
FF and SS may OVERLAP their main column if the main analysis already contains them (for example a hurricane analysis that includes storm surge). Nothing here can tell,
so the Total AAL has a switch to include or leave out the FF / SS columns.

This replaces riskdata.location_aal_by_peril for the screen; riskdata.py is unchanged.
"""
from __future__ import annotations

import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Optional

import pandas as pd

from . import perils as P
from .config import LOCATION_PAGE, WORKERS, redact
from .riskdata import DETAIL_FIELDS, JOIN_CHOICES, LOCATION_FIXED, NUMBER_AT
from .riskdata import diagnose_location_aal as _riskdata_diagnose
from .riskdata import g, gobj

# the fixed columns, with Portfolio Name right after Portfolio ID
LOCATION_COLUMNS = [c for col in LOCATION_FIXED for c in ([col, "Portfolio Name"] if col == "Portfolio ID" else [col])]
SUBPERILS = {"FF": "Fire following", "SS": "Storm surge"}
APPLIES_TO = {"FF": "EQ", "SS": "WS"}                       # the main peril each sub-peril belongs to
RANK = {"": 0, "FF": 1, "SS": 2}                              # in a column list the main peril comes first, then its sub-peril
RATE_UNITS = {"pct": ("% TIV", 100.0, "% of TIV (per $100)"), "permille": ("per 1000 TIV", 1000.0, "per 1,000 of TIV"), "ratio": ("ratio", 1.0, "ratio (AAL / TIV)")}
TIE_COLUMNS = ["AAL sum (locations)", "RMS analysis AAL", "Difference", "Difference %", "Tie-out"]
DEFAULT_TOLERANCE_PCT = 0.5


# ---------------------------------------------------------------------------------------------- reading RMS rows
def _ci(item, key: str):
    """item[key] matching the key without regard to case (your macro does the same); None when absent."""
    if not isinstance(item, dict):
        return None
    if key in item:
        return item[key]
    low = key.lower()
    for k, v in item.items():
        if str(k).lower() == low:
            return v
    return None


def _text(v) -> str:
    """A plain value as text (None / objects -> ''; 12.0 -> '12')."""
    return g({"x": v}, "x") if v is not None else ""


def _num(v) -> Optional[float]:
    try:
        if v is None or v == "" or isinstance(v, bool):
            return None
        n = float(str(v).replace(",", ""))
        return n if n == n else None
    except (TypeError, ValueError):
        return None


def norm_number(v) -> str:
    """A Location Number in a form that compares equal across systems: spaces trimmed / collapsed, one case, and 12.0 is 12."""
    s = "" if v is None else re.sub(r"\s+", " ", str(v)).strip()
    if re.fullmatch(r"-?\d+\.0+", s):
        s = s.split(".")[0]
    return s.upper()


# ---------------------------------------------------------------------------------------------- which analyses are sub-perils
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
    """'Earthquake AAL (GR)' / 'Earthquake FF AAL (GR)'. Every AAL column contains ' AAL (' (the zero-fill, the map and the totals look for that)."""
    return f"{peril} {tag} AAL ({persp})" if tag else f"{peril} AAL ({persp})"


def order_columns(cols: list) -> list:
    """cols = [(peril, tag, persp, label)] in the order they were met -> labels: perils in the order first met, main before its FF / SS, perspectives in the
    order first met."""
    perils, persps = {}, {}
    for peril, _t, persp, _l in cols:
        perils.setdefault(peril, len(perils))
        persps.setdefault(persp, len(persps))
    return [label for _p, _t, _s, label in sorted(cols, key=lambda c: (perils[c[0]], RANK[c[1]], persps[c[2]]))]


# ---------------------------------------------------------------------------------------------- portfolio name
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
    """The analysis's portfolio name. -> (name, where it came from: 'analysis' / 'EDM portfolio list' / '', note).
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


# ---------------------------------------------------------------------------------------------- joining on Location Number
def numbers_index(lmap: dict) -> dict:
    """{normalised Location Number: [location ids]} for one EDM's locations."""
    idx = {}
    for lid, det in (lmap or {}).items():
        nn = norm_number(det[NUMBER_AT])
        if nn:
            idx.setdefault(nn, []).append(lid)
    return idx


def number_for(lid: str, raw: str, lmap: Optional[dict]) -> tuple:
    """-> (normalised Location Number, taken_from_the_EDM). The AAL row's own number first; if RMS gave none, the EDM's number for that Location ID."""
    nn = norm_number(raw)
    if nn or not lmap or lid not in lmap:
        return nn, False
    nn = norm_number(lmap[lid][NUMBER_AT])
    return nn, bool(nn)


def match_by_number(lid: str, nn: str, lmap: dict, nidx: dict, counts: Counter) -> tuple:
    """Which EDM location does an AAL row belong to, joining on Location Number? -> (details or None, outcome)
    outcome: 'id' the Location ID and Number agree | 'number' the number identifies exactly one EDM location | 'id only' there is no number anywhere, so the ID is used |
             'conflict' the ID exists but belongs to a DIFFERENT number | 'ambiguous' the number is used more than once | 'missing' not in the EDM."""
    byid = lmap.get(lid)
    if nn == "":
        return (byid, "id only") if byid else (None, "missing")
    idn = norm_number(byid[NUMBER_AT]) if byid else ""
    if byid and idn == nn:
        return byid, "id"
    cand = nidx.get(nn, ())
    if len(cand) == 1 and counts[nn] == 1:
        return lmap.get(cand[0]), "number"
    if byid:
        return None, "conflict"
    if len(cand) > 1 or counts[nn] > 1:
        return None, "ambiguous"
    return None, "missing"


MATCHED = ("id", "number", "id only")


# ---------------------------------------------------------------------------------------------- the AAL columns, totals, loss rates
_AAL_COL = re.compile(r"^(?P<peril>.+?)(?: (?P<tag>FF|SS))? AAL \((?P<persp>[^)]+)\)$")


def total_label(persp: str) -> str:
    return f"Total AAL ({persp})"


def is_total(col) -> bool:
    return str(col).startswith("Total AAL (")


def aal_columns(df: pd.DataFrame, include_total: bool = False) -> list:
    """The AAL columns of a result, in order (the Total AAL columns only when asked for)."""
    return [c for c in df.columns if _AAL_COL.match(str(c)) and (include_total or not is_total(c))]


def zero_fill_aal(df: pd.DataFrame) -> tuple:
    """Blank AAL values -> 0. A blank means RMS returned no AAL row for that location in that peril / perspective, i.e. no loss. A column with NO values at all
    is left alone (it would be a column of invented zeros). -> (df, number of cells filled)."""
    filled = 0
    for c in aal_columns(df, include_total=True):
        s = pd.to_numeric(df[c], errors="coerce")
        if s.notna().any():
            filled += int(s.isna().sum())
            df[c] = s.fillna(0.0)
    return df, filled


def add_total_aal(df: pd.DataFrame, include_sub: bool = True) -> tuple:
    """Adds 'Total AAL (GR)' - the sum of that perspective's AAL columns - for every perspective that has data. Perspectives are never added together.
    include_sub=False leaves the fire following / storm surge columns out of the sum. -> (df, {total column: [the columns it adds up]})."""
    groups = {}
    for c in aal_columns(df):
        m = _AAL_COL.match(str(c))
        if m.group("tag") and not include_sub:
            continue
        groups.setdefault(m.group("persp"), []).append(c)
    new, made = {}, {}
    for persp, cols in groups.items():
        vals = df[cols].apply(pd.to_numeric, errors="coerce")
        if vals.notna().any().any():
            new[total_label(persp)] = vals.fillna(0.0).sum(axis=1)
            made[total_label(persp)] = cols
    return (pd.concat([df, pd.DataFrame(new, index=df.index)], axis=1) if new else df), made


def rate_label(col: str, unit: str = "pct") -> str:
    """'Earthquake FF AAL (GR)' -> 'Earthquake FF loss rate % TIV (GR)';  'Total AAL (GR)' -> 'Total loss rate % TIV (GR)'."""
    m = _AAL_COL.match(str(col))
    base = "Total" if is_total(col) else m.group("peril") + (f" {m.group('tag')}" if m.group("tag") else "")
    return f"{base} loss rate {RATE_UNITS[unit][0]} ({m.group('persp')})"


def add_loss_rates(df: pd.DataFrame, unit: str = "pct") -> tuple:
    """Adds a loss-rate column (AAL / TIV) for every AAL column, the Total AAL columns included. A location whose TIV is 0 or unknown gets a blank rate.
    unit: 'pct' (% of TIV = per $100), 'permille' (per 1,000) or 'ratio'. -> (df, [the new columns]); nothing is added when there is no TIV."""
    unit = unit if unit in RATE_UNITS else "pct"
    if "TIV" not in df.columns:
        return df, []
    tiv = pd.to_numeric(df["TIV"], errors="coerce")
    tiv = tiv.where(tiv > 0)
    if not tiv.notna().any():
        return df, []
    mult, new = RATE_UNITS[unit][1], {}
    for c in aal_columns(df, include_total=True):
        s = pd.to_numeric(df[c], errors="coerce")
        if s.notna().any():
            new[rate_label(c, unit)] = s / tiv * mult
    return (pd.concat([df, pd.DataFrame(new, index=df.index)], axis=1) if new else df), list(new)


def rate_columns(df: pd.DataFrame) -> list:
    return [c for c in df.columns if " loss rate " in str(c)]


def column_totals(df: pd.DataFrame, made: Optional[dict] = None) -> pd.DataFrame:
    """One row per AAL column: peril, sub-peril, perspective, how many locations, how many have a loss, and the total AAL. A Total AAL column says what it is made of.
    Fire following (FF) and storm surge (SS) totals are listed as they are - nothing here adds columns together."""
    rows = []
    for c in df.columns:
        m = _AAL_COL.match(str(c))
        if not m:
            continue
        v = pd.to_numeric(df[c], errors="coerce")
        tot = is_total(c)
        rows.append({"Column": c, "Peril": "All perils" if tot else m.group("peril"), "Sub-peril": "" if tot else SUBPERILS.get(m.group("tag") or "", ""),
                     "Perspective": m.group("persp"), "Locations": int(len(v)), "With a loss": int((v > 0).sum()), "Total AAL": float(v.sum()),
                     "Largest location AAL": float(v.max()) if v.notna().any() else 0.0, "Made of": " + ".join((made or {}).get(c, [])) if tot else ""})
    return pd.DataFrame(rows, columns=["Column", "Peril", "Sub-peril", "Perspective", "Locations", "With a loss", "Total AAL", "Largest location AAL", "Made of"])


# ---------------------------------------------------------------------------------------------- tie-out to RMS's own AAL
def rms_analysis_aal(rd, aid, meta: dict, persps: list) -> tuple:
    """RMS's own analysis-level AAL (the 'Average annual loss' of the results screen) for each perspective. -> ({perspective: AAL}, error text). Never raises."""
    try:
        r = rd.ep_and_stats(aid, meta, list(persps))
    except Exception as exc:                                                       # noqa: BLE001
        return {}, redact(f"{type(exc).__name__}: {exc}", getattr(rd, "key", ""))[:200]
    stats = r.get("stats") if isinstance(r, dict) else None
    out = {}
    for p in persps:
        v = _num(((stats or {}).get(p) or {}).get("purePremium"))
        if v is not None:
            out[p] = v
    errs = r.get("errors") if isinstance(r, dict) else None
    return out, redact("; ".join(str(e) for e in (errs or [])), getattr(rd, "key", ""))[:200]


def tie_result(rms, rms_err: str, loc_sum: float, has_rows: bool, complete: bool, top_n: int, tolerance_pct: float, persp: str) -> dict:
    """Compare the location AAL, added up, with RMS's analysis-level AAL. Ties when the difference is within the tolerance (and never fails on less than 1 currency unit)."""
    out = {"AAL sum (locations)": round(loc_sum, 2) if has_rows else None, "RMS analysis AAL": rms, "Difference": None, "Difference %": None, "Tie-out": ""}
    if not has_rows:
        out["Tie-out"] = "Not checked - no location AAL rows"
    elif not complete:
        out["Tie-out"] = f"Not checked - only the largest {top_n:,} locations were read" if top_n else "Not checked - not every AAL row could be read"
    elif rms is None:
        out["Tie-out"] = f"Not checked - RMS gave no analysis-level AAL for {persp}" + (f" ({rms_err})" if rms_err else "")
    else:
        diff = loc_sum - rms
        out["Difference"] = round(diff, 2)
        out["Difference %"] = round(diff / rms * 100.0, 4) if rms else None
        out["Tie-out"] = "Ties" if abs(diff) <= max(1.0, abs(rms) * tolerance_pct / 100.0) else "GAP"
    return out


def tie_out_frame(log: pd.DataFrame) -> pd.DataFrame:
    """The tie-out part of the log: one row per analysis and perspective that was looked at."""
    cols = ["Analysis ID", "Analysis Name", "Peril", "Sub-peril", "Perspective", "Column"] + TIE_COLUMNS
    if log is None or log.empty or "Tie-out" not in log.columns:
        return pd.DataFrame(columns=cols)
    d = log[log["Tie-out"].fillna("").astype(str).ne("")]
    return d.reindex(columns=cols).reset_index(drop=True)


def tie_out_summary(log: pd.DataFrame) -> dict:
    t = log["Tie-out"].fillna("").astype(str) if log is not None and not log.empty and "Tie-out" in log.columns else pd.Series([], dtype=str)
    ties, gaps = int((t == "Ties").sum()), int((t == "GAP").sum())
    return {"ties": ties, "gaps": gaps, "checked": ties + gaps, "not_checked": int(t.str.startswith("Not checked").sum())}


# ---------------------------------------------------------------------------------------------- the AAL by location
def location_aal_by_peril(rd, requests_: list, progress: Optional[Callable[[float, str], None]] = None, max_rows: Optional[int] = None,
                          with_details: bool = True, refresh_locations: bool = False, join_on: str = "id", check_totals: bool = False,
                          tolerance_pct: float = DEFAULT_TOLERANCE_PCT) -> tuple:
    """One row per location, one AAL column per peril, sub-peril and perspective, with address / TIV from the EDM.
    requests_ = [{'analysis_id': '123', 'perspectives': ['GR', 'GU']}]. The AAL pages of every perspective, the EDM's locations and (with check_totals) RMS's own
    analysis-level AAL are read AT THE SAME TIME; an EDM is read once however many analyses use it.

    join_on = 'id'     the AAL row is matched to the EDM location (and to the same location in other analyses - the FF and SS ones too) by RMS's Location ID;
              'number' ... by the Location Number (see the top of this file for exactly how, and why it no longer comes back blank).
    check_totals       also compare each analysis's location AAL, added up, with RMS's own AAL (tolerance_pct, default 0.5 %).
    -> (DataFrame, log DataFrame - one row per analysis and perspective, with its sub-peril, join counts and tie-out)."""
    by_number = join_on == "number"
    join_label = JOIN_CHOICES["number" if by_number else "id"]
    out_rows, cols_seen, log, edm_cache, detail_futs, num_index, pname_cache, col_owner = {}, [], [], {}, {}, {}, {}, {}
    n = len(requests_)
    pool = ThreadPoolExecutor(max_workers=6)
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
            stats_fut = pool.submit(rms_analysis_aal, rd, aid, meta, persps) if check_totals else None
            lmap, lerr = (None, "")
            if edm_id in detail_futs:
                lmap, lerr = wait(detail_futs[edm_id])
            rms_aal, rms_err = wait(stats_fut) if stats_fut is not None else ({}, "")
            currency = g(gobj(meta, "currency"), "currencyCode")
            nidx = {}
            if by_number and lmap:
                nidx = num_index.setdefault(edm_id, numbers_index(lmap))
            for p in persps:
                items, err = wait(futs[p])
                col = column_label(peril, tag, p)
                if col not in [c[3] for c in cols_seen]:
                    cols_seen.append((peril, tag, p, col))
                ids_ = [_text(_ci(it, "locationId")) for it in items]
                raws = [_text(_ci(it, "locationNumber")) for it in items]
                nums, froms, counts = [""] * len(items), [False] * len(items), Counter()
                if by_number:
                    pairs = [number_for(lid, raw, lmap) for lid, raw in zip(ids_, raws)]
                    nums, froms = [a for a, _b in pairs], [b for _a, b in pairs]
                    counts = Counter(x for x in nums if x)
                tally, loc_sum, owner = Counter(), 0.0, col_owner.setdefault(col, aid)
                for it, lid, raw, nn, fe in zip(items, ids_, raws, nums, froms):
                    shared = by_number and nn != "" and counts[nn] == 1          # a number used once in this AAL result can identify a location
                    key = ("n", nn) if shared else ("i", edm_id, lid)
                    row = out_rows.get(key)
                    if row is None:
                        row = dict.fromkeys(LOCATION_COLUMNS, "")
                        row.update({"EDM Name": g(meta, "exposureName"), "Portfolio ID": pinfo["Portfolio ID"], "Portfolio Name": pname, "Location ID": lid,
                                    "Location Name": _text(_ci(it, "locationName")), "Location Number": raw, "Currency": currency, "_sub": bool(tag)})
                        out_rows[key] = row
                    elif (row.get("_sub") and not tag) or (not row["Portfolio Name"] and pname):    # the MAIN analysis's portfolio is the row's portfolio, whatever
                        row.update({"Portfolio ID": pinfo["Portfolio ID"], "Portfolio Name": pname, "_sub": bool(tag)})     # order they were picked in; a name beats no name
                    det = None
                    if lmap:
                        if by_number:
                            det, outcome = match_by_number(lid, nn, lmap, nidx, counts)
                            tally[outcome] += 1
                            tally["from_edm"] += 1 if (fe and outcome in MATCHED) else 0
                        else:
                            det = lmap.get(lid)
                            tally["id" if det else "missing"] += 1
                    if det:
                        if not row.get("_matched"):
                            for k, v in zip(DETAIL_FIELDS, det):
                                if v not in ("", None):
                                    row[k] = v
                            row["_matched"] = True
                    v = _ci(it, "aal")
                    loc_sum += _num(v) or 0.0
                    if col in row and owner != aid:                            # another analysis already filled this column on this row
                        tally["overwritten"] += 1
                    row[col] = v
                matched = sum(tally[k] for k in MATCHED)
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
                elif by_number:
                    bad = [(tally["conflict"], "row(s) have a Location Number that differs from the EDM's number for the same Location ID, so they were not joined"),
                           (tally["ambiguous"], "row(s) share a Location Number used more than once, so they were not joined"),
                           (tally["missing"], "AAL row(s) not found in the EDM location list")]
                    info = [(tally["from_edm"], "Location Number(s) were not on the AAL rows, so they were taken from the EDM by Location ID"),
                            (tally["id only"], "location(s) have no Location Number anywhere, so they were matched by Location ID"),
                            (tally["number"], "row(s) matched by Location Number where the Location ID did not")]
                    parts = [f"{k:,} {t}" for k, t in bad + info if k]
                    msg = "OK" + (" - " + "; ".join(parts) if parts else "")
                    if matched == 0:                                            # show both sides, so a difference in how the numbers are written can be seen
                        a_s = [r for r in raws if r.strip()][:3] or ["(blank)"]
                        e_s = [d[NUMBER_AT] for d in list(lmap.values())[:200] if d[NUMBER_AT]][:3] or ["(blank)"]
                        msg += f" | Nothing joined: AAL Location Numbers look like {a_s}; EDM Location Numbers look like {e_s}"
                elif matched < len(items):
                    msg = f"OK - {len(items) - matched:,} AAL row(s) not found in the EDM location list"
                else:
                    msg = "OK"
                if sub_note:
                    msg += f" | Sub-peril: {sub_note}"
                if pname_note:
                    msg += f" | Portfolio name: {pname_note}"
                if tally["overwritten"]:
                    msg += f" | {col} was already filled by another analysis for {tally['overwritten']:,} location(s): those values were overwritten"
                tie = {}
                if check_totals:
                    complete = not err and (not max_rows or len(items) < int(max_rows))
                    tie = tie_result(rms_aal.get(p), rms_err, loc_sum, bool(items), complete, int(max_rows or 0), tolerance_pct, p)
                note(p, msg, len(items), matched, **base, **pinfo, EDM_ID=edm_id, **{"Sub-peril from": how, "Column": col, "Numbers from EDM": tally["from_edm"],
                     "Number conflicts": tally["conflict"], "Ambiguous (not joined)": tally["ambiguous"], "Overwritten cells": tally["overwritten"],
                     "EDM locations": rd.detail_sources.get(str(edm_id), "") if with_details else "not requested"}, **tie)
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


# ---------------------------------------------------------------------------------------------- the quick test
def diagnose_location_aal(rd, analysis_id, perspective: str = "GR", join_on: str = "id") -> list:
    """The step-by-step test of the first analysis. Steps 1 to 5 are riskdata's; for a Location Number join, step 6 looks at the numbers on both sides and says why
    they do or do not join. -> [{'Step', 'OK', 'Detail'}]."""
    steps = _riskdata_diagnose(rd, analysis_id, perspective, join_on)
    if join_on != "number":
        return steps
    steps = [s for s in steps if not s["Step"].startswith("6.")]
    if len(steps) < 5 or not all(s["OK"] for s in steps):
        return steps
    meta, _why = rd.get_meta_ex(analysis_id)
    aid = g(meta, "analysisId") or str(analysis_id)
    items, _err = rd.location_aal(aid, perspective, max_rows=200)
    edm_id, _how = rd.resolve_edm(meta)
    lmap, lerr = rd.location_details(edm_id)
    if not lmap:
        steps.append({"Step": "6. Location Numbers", "OK": False, "Detail": f"the EDM's locations could not be read ({lerr[:100]})"})
        return steps
    ids_ = [_text(_ci(it, "locationId")) for it in items]
    raws = [_text(_ci(it, "locationNumber")) for it in items]
    pairs = [number_for(lid, raw, lmap) for lid, raw in zip(ids_, raws)]
    counts = Counter(a for a, _b in pairs if a)
    nidx = numbers_index(lmap)
    out = Counter(match_by_number(lid, nn, lmap, nidx, counts)[1] for lid, (nn, _fe) in zip(ids_, pairs))
    have = sum(1 for r in raws if r.strip())
    edm_have = sum(1 for d in lmap.values() if d[NUMBER_AT])
    a_s = [r for r in raws if r.strip()][:3] or ["(none)"]
    e_s = [d[NUMBER_AT] for d in list(lmap.values())[:200] if d[NUMBER_AT]][:3] or ["(none)"]
    joined = sum(out[k] for k in MATCHED)
    detail = (f"{have} of {len(items)} sample AAL rows carry a Location Number (e.g. {a_s}); {edm_have:,} of {len(lmap):,} EDM locations do (e.g. {e_s}). "
              f"Of the {len(items)} sample rows: {out['id']} join (ID and number agree), {out['number']} by number alone, {out['id only']} by ID (no number anywhere), "
              f"{out['conflict']} have a number that differs from the EDM's for the same ID, {out['ambiguous']} share a number, {out['missing']} are not in the EDM.")
    if not have and joined:
        detail += " RMS did not return Location Numbers on the AAL rows, so they are taken from the EDM by Location ID."
    if not joined:
        detail += " Nothing joins: use 'Location ID' as the join, or check how the numbers are written on each side."
    steps.append({"Step": "6. Location Numbers", "OK": bool(joined), "Detail": detail})
    return steps
