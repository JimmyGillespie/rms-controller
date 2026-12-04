"""Shared Streamlit helpers: connection + saved keys, layout pieces, safe tables, download cards, the search bar, the shared analyses list, the map."""
from __future__ import annotations

import hashlib
import html as _html
import inspect
import io
import re
import time
from dataclasses import dataclass
from typing import Optional

import pandas as pd
import streamlit as st

from .. import analyses as an
from .. import exports
from .. import search as S
from ..config import DEFAULT_HOST, DISPLAY_ROWS, clean_key, env_lookup, fingerprint, redact
from ..http import Http
from ..keys import NAMES, KeyStore, user_from_headers
from ..riskdata import RiskData, analyses_frame, g
from ..saver import Saver

ss = st.session_state


def _ver(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3]) or (0,)


# Streamlit 1.50+ takes width="stretch"; older versions take use_container_width.
STRETCH = {"width": "stretch"} if _ver(st.__version__) >= (1, 50) else {"use_container_width": True}
MIME = {"csv": "text/csv", "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "json": "application/json",
        "zip": "application/zip", "txt": "text/plain"}
# Optional niceties, used only where this Streamlit version supports them: an icon on buttons, and a download that does not re-run the page.
ICON_DL = {"icon": ":material/download:"} if "icon" in inspect.signature(st.download_button).parameters else {}
ICON_SAVE = {"icon": ":material/save:"} if "icon" in inspect.signature(st.button).parameters else {}
NO_RERUN = {"on_click": "ignore"} if _ver(st.__version__) >= (1, 43) else {}


@dataclass
class Conn:
    host: str
    li_key: str
    risk_key: str
    verify: bool = True
    resource_group_id: str = ""
    grouping_key: str = ""                 # GROUPING_API_KEY if set, otherwise the Risk Data key is offered to the Grouping API
    grouping_resource_group_id: str = ""

    def http(self) -> Http:
        return Http(verify=self.verify)

    def risk(self) -> RiskData:
        return RiskData(self.http(), self.host, self.risk_key, self.resource_group_id)


# ---------------------------------------------------------------------------------------------- settings and saved keys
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


def get_keystore() -> KeyStore:
    roots = get_saver().roots
    return KeyStore(roots[0] if roots else None, secret("RC_KEYS_SECRET"))


def current_user() -> str:
    try:
        return user_from_headers(dict(st.context.headers)) or "shared"
    except Exception:                                                         # noqa: BLE001
        return "shared"


def _saved() -> dict:
    if "_saved_keys" not in ss:
        ss["_saved_keys"] = get_keystore().load(current_user())
    return ss["_saved_keys"]


def _save_typed() -> None:
    """Button callback: save whatever was typed, then clear the boxes."""
    typed = {n: clean_key(ss.get(f"typed_{n}", "")) for n in NAMES}
    ok, msg = get_keystore().save(current_user(), typed)
    ss["_keys_msg"] = ("ok", "Saved. They are used automatically next time.") if ok else ("err", msg)
    ss["_saved_keys"] = get_keystore().load(current_user())
    for n in NAMES:
        ss[f"typed_{n}"] = ""


def _forget(name: str) -> None:
    get_keystore().forget(current_user(), name)
    ss["_saved_keys"] = get_keystore().load(current_user())
    ss["_keys_msg"] = ("ok", "Forgotten.")


def key_box(label: str, name: str, help_text: str) -> str:
    """One API key: the environment variable if set, else the saved key, else a box to type it in. No input box is drawn for a key that
    is already known, so a browser cannot autofill a saved login into it."""
    env = clean_key(secret(name))
    if env:
        st.markdown(f"**{label}**  \n:green[ready] from `{name}` ({fingerprint(env)})")
        return env
    saved = clean_key(_saved().get(name, ""))
    if saved:
        st.markdown(f"**{label}**  \n:green[ready] your saved key ({fingerprint(saved)})")
        st.button("Forget this key", key=f"forget_{name}", on_click=_forget, args=(name,))
        return saved
    return clean_key(st.text_input(label, type="password", help=help_text, key=f"typed_{name}", autocomplete="off",
                                   placeholder=f"paste the key (or set {name} as an environment variable)"))


def connection_panel() -> Conn:
    ready = all(clean_key(secret(n)) or clean_key(_saved().get(n, "")) for n in NAMES)
    with st.expander("Connection and API keys", expanded=not ready):
        host = st.text_input("RMS host", value=secret("RMS_HOST") or DEFAULT_HOST, help="Your tenant's RMS host, shared by every API below.")
        c1, c2 = st.columns(2)
        with c1:
            li_key = key_box("Location Intelligence key", "LI_API_KEY", "Geocoder and the hazard lookups (li/* endpoints).")
        with c2:
            risk_key = key_box("Risk Data key", "RISKDATA_API_KEY", "EDM / analysis lists, import, delete, results, PLT, ELT.")
        store = get_keystore()
        if any(clean_key(ss.get(f"typed_{n}", "")) for n in NAMES):
            if store.available:
                st.button("Save these keys on this server", key="save_keys", on_click=_save_typed,
                          help="Stored encrypted, for you only. " + store.protection[0].upper() + store.protection[1:] + ".")
            else:
                st.caption("Saving keys needs the 'cryptography' package and a writable save folder.")
        msg = ss.pop("_keys_msg", None)
        if msg:
            (st.success if msg[0] == "ok" else st.error)(msg[1])
        rg = st.text_input("Resource group ID (optional)", value=secret("RMS_RESOURCE_GROUP_ID"), key="rg_id",
                           help="Sent with delete and import calls. Leave blank to use the one RMS lists for your key.")
        conn = Conn(host=host.strip(), li_key=li_key, risk_key=risk_key,
                    verify=secret("RC_VERIFY_SSL", "1").lower() not in ("0", "false", "no"), resource_group_id=rg.strip(),
                    grouping_key=clean_key(secret("GROUPING_API_KEY")) or risk_key, grouping_resource_group_id=secret("GROUPING_RESOURCE_GROUP_ID") or rg.strip())
        if st.button("Test connections", key="conn_test_btn"):
            ss["conn_test"] = test_connections(conn)
        for r in ss.get("conn_test", []):
            st.markdown(f"{':green[OK]' if r['ok'] else ':red[Failed]'} **{r['name']}** - {r['detail']}")
        st.caption("Keys are never shown, logged or put in exports. Saved results go to: " + get_saver().label)
    return conn


def test_connections(conn: Conn) -> list:
    out = []
    http = conn.http()
    if not conn.li_key:
        out.append({"name": "Location Intelligence", "ok": False, "detail": "no key set"})
    else:
        r = http.post(f"https://{conn.host}/li/geocode/latest", conn.li_key, {"countryScheme": "ISO2A", "countryCode": "US", "cityName": "Newark", "admin1Code": "CA"})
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
    st.markdown(f'<div class="pg-title">{_html.escape(text)}</div>' + (f'<div class="pg-sub">{_html.escape(sub)}</div>' if sub else ""), unsafe_allow_html=True)


def section(text: str) -> None:
    st.markdown(f'<div class="h-sec">{_html.escape(text)}</div>', unsafe_allow_html=True)


def kpis(items: list) -> None:
    """items: [(label, value, caption, colour)]"""
    cards = "".join(f'<div class="kpi" style="border-left-color:{c}"><div class="kl">{_html.escape(str(a))}</div>'
                    f'<div class="kv">{_html.escape(str(v))}</div><div class="kc">{_html.escape(str(cap))}</div></div>' for a, v, cap, c in items)
    st.markdown(f'<div class="kpis">{cards}</div>', unsafe_allow_html=True)


def need_key(conn: Conn, which: str) -> bool:
    key, name = (conn.li_key, "LI_API_KEY") if which == "li" else (conn.risk_key, "RISKDATA_API_KEY")
    if not key:
        st.warning(f"No {name}. Open 'Connection and API keys' at the top and paste it (you can save it), or set {name} in the Vars tab.")
        return False
    return True


# ---------------------------------------------------------------------------------------------- tables, files
def arrow_safe(df: pd.DataFrame) -> pd.DataFrame:
    """Streamlit tables cannot show a column that mixes text and numbers: turn such columns into text (display only)."""
    if df is None or df.empty:
        return df
    out = df
    for c in df.columns:
        if df[c].dtype == object and len({type(v) for v in df[c] if v is not None and v == v}) > 1:
            if out is df:
                out = df.copy()
            out[c] = df[c].map(lambda v: "" if v is None or v != v else str(v))
    return out


def dataframe(df: pd.DataFrame, max_rows: int = DISPLAY_ROWS, **kw):
    """st.dataframe that never fails on mixed columns and never sends more than max_rows rows to the browser (downloads have every row)."""
    if df is not None and len(df) > max_rows:
        st.caption(f"Showing the first {max_rows:,} of {len(df):,} rows. Downloads have every row.")
        df = df.head(max_rows)
    return st.dataframe(arrow_safe(df), **kw)


def colsig(columns) -> str:
    return hashlib.md5("|".join(map(str, columns)).encode("utf-8")).hexdigest()[:6]


def numeric_cfg(df: pd.DataFrame, id_cols=("analysisId", "appAnalysisId", "exposureId", "exposureResourceId", "Location ID")) -> dict:
    return {c: st.column_config.NumberColumn(c, format="%d") for c in id_cols if c in df.columns and pd.api.types.is_numeric_dtype(df[c])}


def read_table(uploaded) -> Optional[pd.DataFrame]:
    """CSV or Excel upload -> DataFrame of text (leading zeros stay)."""
    if uploaded is None:
        return None
    try:
        data = uploaded.getvalue()
        if uploaded.name.lower().endswith(".csv"):
            for enc in ("utf-8-sig", "latin-1"):
                try:
                    return pd.read_csv(io.BytesIO(data), dtype=str, keep_default_na=False, encoding=enc)
                except UnicodeDecodeError:
                    continue
        return pd.read_excel(io.BytesIO(data), dtype=str, keep_default_na=False)
    except Exception as exc:                                                  # noqa: BLE001
        st.error(f"Could not read {uploaded.name}: {exc}")
        return None


# ---------------------------------------------------------------------------------------------- downloads
FILE_TYPES = {"csv": ("CSV", "#2E7D5B", "Opens in Excel"), "xlsx": ("XLSX", "#1D6F42", "Excel workbook"), "json": ("JSON", "#B7791F", "Data file"),
              "zip": ("ZIP", "#6D597A", "Several files in one"), "txt": ("TXT", "#5B6478", "Text file")}
_DL_CSS = """<style>
.dl-top{display:flex;align-items:center;justify-content:space-between;margin-bottom:6px}
.dl-chip{color:#fff;font-size:.68rem;font-weight:800;letter-spacing:.08em;padding:2px 9px;border-radius:999px}
.dl-size{font-size:.74rem;opacity:.6}
.dl-title{font-weight:650;font-size:.95rem;line-height:1.25;margin-bottom:2px}
.dl-hint{font-size:.76rem;opacity:.65}
.dl-name{font-size:.7rem;opacity:.5;word-break:break-all;margin:3px 0 8px}
</style>"""


def dl_css() -> None:
    st.markdown(_DL_CSS, unsafe_allow_html=True)


def human_size(n: int) -> str:
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:,.0f} {unit}" if unit == "B" else f"{n:,.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


ACRONYMS = {"aal", "plt", "elt", "edm", "edms", "ep", "rds", "tiv", "rms", "loc", "acc", "csv", "json", "xlsx", "li"}


def pretty_title(name: str) -> str:
    """'location_aal_20261203_204655.csv' -> 'Location AAL' (the time stamp and extension are left to the file name line)."""
    stem = name.rsplit(".", 1)[0]
    stem = re.sub(r"[_-]?\d{8}[_-]\d{6}", "", stem)
    words = [w.upper() if w.lower() in ACRONYMS else w for w in re.sub(r"[_-]+", " ", stem).split()]
    text = " ".join(words)
    return (text[:1].upper() + text[1:]) if text else name


def dl_button(label: str, data, file_name: str, key: str, primary: bool = False, **kw):
    """A download button with a download icon, full width, and no page re-run (where this Streamlit supports it)."""
    return st.download_button(label, data=data, file_name=file_name, mime=MIME.get(file_name.rsplit(".", 1)[-1].lower(), "application/octet-stream"),
                              key=key, type="primary" if primary else "secondary", **STRETCH, **ICON_DL, **NO_RERUN, **kw)


def download_card(name: str, data, key: str, primary: bool = False, title: str = "") -> None:
    """One file as a card: type chip, size, a readable title, what it is, the real file name, and a Download button."""
    ext = name.rsplit(".", 1)[-1].lower()
    chip, colour, hint = FILE_TYPES.get(ext, (ext.upper()[:4], "#5B6478", "File"))
    with st.container(border=True):
        st.markdown(f'<div class="dl-top"><span class="dl-chip" style="background:{colour}">{_html.escape(chip)}</span>'
                    f'<span class="dl-size">{human_size(len(data))}</span></div>'
                    f'<div class="dl-title">{_html.escape(title or pretty_title(name))}</div><div class="dl-hint">{_html.escape(hint)}</div>'
                    f'<div class="dl-name">{_html.escape(name)}</div>', unsafe_allow_html=True)
        dl_button("Download", data, name, key, primary=primary)


def downloads(feature: str, label: str, files: dict, info: Optional[dict] = None, key: str = "dl", save_files: Optional[dict] = None) -> None:
    """The files of a result as download cards (3 per row), an 'all files' ZIP when there are several, and a 'Save a copy on the server' button.
    files = {file name: bytes}."""
    if not files:
        return
    dl_css()
    cards = dict(files)
    total = sum(len(d) for d in files.values())
    if len(files) > 1 and total <= 50_000_000 and not any(n.endswith(".zip") for n in files):
        sig = (key, tuple((n, len(d)) for n, d in files.items()))
        cache = ss.setdefault("_zip_cache", {})
        if sig not in cache:
            cache.clear()
            cache[sig] = exports.zip_bytes(files)
        cards[f"{exports.slug(feature, 30)}_all_files.zip"] = cache[sig]
    names = list(cards)
    for start in range(0, len(names), 3):
        for col, name in zip(st.columns(3), names[start:start + 3]):
            with col:
                download_card(name, cards[name], f"{key}_{name}", primary=(name == names[0]),
                              title="All files (ZIP)" if name.endswith("_all_files.zip") else "")
    if st.button("Save a copy on the server", key=f"{key}_save", help="Writes the files to a timestamped folder (see Saved files). API keys are never written.",
                 **ICON_SAVE):
        res = get_saver().save(feature, label, save_files or files, info)
        st.success("Saved to " + "; ".join(res["folders"])) if res["folders"] else st.error("Could not save: " + res["error"] + " Use the download buttons instead.")


# ---------------------------------------------------------------------------------------------- the shared analyses list
@st.cache_resource(show_spinner=False)
def analyses_store() -> dict:
    """Held for everyone using the same key until the server restarts, so a second visit does not read the list again."""
    return {}


def _akey(conn: Conn) -> str:
    return hashlib.sha256((conn.host + "|" + conn.risk_key).encode("utf-8")).hexdigest()[:16]


def cached_analyses(conn: Conn) -> Optional[dict]:
    return analyses_store().get(_akey(conn))


def drop_cached_analyses(conn: Conn) -> None:
    analyses_store().pop(_akey(conn), None)


def load_analyses(conn: Conn, max_rows: Optional[int] = None, incremental: bool = False) -> Optional[pd.DataFrame]:
    """Read the analyses (newest created first). incremental=True reads only what is newer than the held list - usually one request."""
    held = cached_analyses(conn)
    base = held["df"] if (incremental and held) else None
    if base is not None and not RiskData.SORT_OK.get(conn.host):                      # RMS never sorted for us: cannot stop early safely
        base = None
    known = set(base["analysisId"].astype(str)) if base is not None else None
    bar = st.progress(0.0, text="Reading analyses from RMS...")
    t0 = time.time()
    rd = conn.risk()
    items, err = rd.list_analyses(max_rows=max_rows, progress=lambda n: bar.progress(min(0.95, n / max(max_rows or 12000, 1)), text=f"{n:,} analyses read"),
                                  stop_fn=(lambda pg: any(g(i, "analysisId") in known for i in pg)) if known is not None else None)
    bar.empty()
    if err and not items:
        st.error("Could not read the analyses. " + redact(err, conn.risk_key))
        return None
    if err:
        st.warning("Stopped early: " + redact(err, conn.risk_key))
    new = sum(1 for i in items if g(i, "analysisId") not in known) if known is not None else None
    df = an.merge_new(base, analyses_frame(items)) if base is not None else an.with_search_column(analyses_frame(items))
    analyses_store()[_akey(conn)] = {"df": df, "when": pd.Timestamp.now().strftime("%d/%m/%Y %H:%M"), "seconds": round(time.time() - t0, 1), "new": new}
    return df


PICK_COLS = ["analysisId", "appAnalysisId", "analysisName", "peril", "exposureName", "engineType", "isGroup", "analysisStatus", "username"]


def analyses_loader(conn: Conn, key: str) -> Optional[pd.DataFrame]:
    """The load / refresh controls. Returns the held analyses (or None)."""
    held = cached_analyses(conn)
    c1, c2, c3, c4 = st.columns([2.4, 1.2, 1.4, 1.4])
    mx = c2.number_input("Max to read (0 = all)", min_value=0, value=0, step=1000, key=f"{key}_max", help="Newest analyses are read first.")
    if held is None:
        if c3.button("Load analyses from RMS", key=f"{key}_load", type="primary", **STRETCH) and need_key(conn, "risk"):
            load_analyses(conn, int(mx) or None)
    else:
        if c3.button("Check for new", key=f"{key}_new", **STRETCH, help="Reads only analyses newer than the ones already held."):
            load_analyses(conn, None, incremental=True)
        if c4.button("Reload all", key=f"{key}_reload", **STRETCH):
            load_analyses(conn, int(mx) or None)
    held = cached_analyses(conn)
    if held is None:
        c1.caption("Not loaded yet.")
        return None
    extra = f", {held['new']} new" if held.get("new") else ""
    c1.caption(f"{len(held['df']):,} analyses, newest first - loaded {held['when']} in {held['seconds']} s{extra}")
    return held["df"]


def created_text(df: pd.DataFrame) -> pd.Series:
    return df["created"].dt.strftime("%d/%m/%Y %H:%M").fillna("") if "created" in df.columns else pd.Series("", index=df.index)


# ---------------------------------------------------------------------------------------------- the search bar
SEARCH_PLACEHOLDER = 'Quote*    flood|wind    -test    edm:Prop*    id:2889629    "US County"'
SELECT_ALL_MAX = 200
KIND_CHOICES = {"all": "All", "single": "Single analyses", "groups": "Groups only"}


def _keep_valid(key: str, options: list) -> None:
    """A multiselect whose saved choice is no longer in the list (after a reload) would raise: drop the stale values first."""
    if key in ss:
        ss[key] = [v for v in ss[key] if v in options]


def search_controls(df: pd.DataFrame, key: str, *, sort: bool = True, filters: bool = True) -> tuple:
    """The search box, the 'Match' choice, a sort and the column filters for the analyses list. -> (rows that match, the parsed query).
    The widgets are keyed <key>_q, _mode, _sort, _edm, _peril, _user, _status, _engine, _kind, _usedates, _from, _to."""
    c1, c2, c3 = st.columns([4, 1.3, 1.7])
    text = c1.text_input("Search name, EDM, peril, user or ID", key=f"{key}_q", placeholder=SEARCH_PLACEHOLDER,
                         help="Every word must match. * ? and % are wildcards (Quote* starts with Quote), -word leaves it out, a|b means either, "
                              'edm:Prop* looks in one field, "two words" keeps them together. Open "Search tips" for the full list.')
    mode = c2.selectbox("Match", S.MODES, key=f"{key}_mode", help="How a plain word is matched. A word with * ? or % always has to match the whole value.")
    how = c3.selectbox("Sort", list(S.SORTS), format_func=S.SORTS.get, key=f"{key}_sort") if sort else "newest"
    with st.expander("Search tips"):
        st.markdown(S.SYNTAX_HELP)
    opts = {}
    if filters:
        fac = S.facets(df)
        names = {"edm": "edms", "peril": "perils", "user": "users", "status": "statuses", "engine": "engines"}
        for n, f in names.items():
            _keep_valid(f"{key}_{n}", fac[f])
        with st.expander("Filters", expanded=any(ss.get(f"{key}_{n}") for n in names) or ss.get(f"{key}_kind", KIND_CHOICES["all"]) != KIND_CHOICES["all"]
                         or bool(ss.get(f"{key}_usedates"))):
            a, b, c = st.columns(3)
            opts["edms"] = a.multiselect("EDM", fac["edms"], key=f"{key}_edm")
            opts["perils"] = b.multiselect("Peril", fac["perils"], key=f"{key}_peril")
            opts["users"] = c.multiselect("Created by", fac["users"], key=f"{key}_user")
            d, e, f = st.columns(3)
            opts["statuses"] = d.multiselect("Status", fac["statuses"], key=f"{key}_status")
            opts["engines"] = e.multiselect("Engine", fac["engines"], key=f"{key}_engine")
            kind_label = f.radio("Show", list(KIND_CHOICES.values()), horizontal=True, key=f"{key}_kind")
            opts["kind"] = next(k for k, v in KIND_CHOICES.items() if v == kind_label)
            if st.checkbox("Limit by created date", key=f"{key}_usedates"):
                g1, g2 = st.columns(2)
                opts["created_from"], opts["created_to"] = g1.date_input("From", key=f"{key}_from"), g2.date_input("To", key=f"{key}_to")
    view, q = S.filter_analyses(df, text, mode, sort=how, **opts)
    if q.error:
        st.warning(q.error)
    elif (text or "").strip():
        st.caption("Searching for: " + q.describe())
    for note in q.notes:
        st.caption(note)
    return view, q


def pick_analyses(conn: Conn, key: str, multi: bool = True, height: int = 300) -> list:
    """Pick analyses from the shared list (or paste IDs). -> long analysisId strings, in the order picked."""
    df = analyses_loader(conn, key)
    ids: list = []
    if df is not None and not df.empty:
        view, _q = search_controls(df, key)
        shown = view.head(1500)
        st.caption(f"{len(view):,} of {len(df):,} match" + (f" - showing the first {len(shown):,}; search or filter to narrow" if len(view) > len(shown) else "") +
                   ". Select " + ("one or more rows." if multi else "one row."))
        table = shown[[c for c in PICK_COLS if c in shown.columns]].copy()
        table.insert(0, "Created", created_text(shown))
        ev = st.dataframe(arrow_safe(table), hide_index=True, on_select="rerun", selection_mode="multi-row" if multi else "single-row", key=f"{key}_tbl",
                          height=height, column_config=numeric_cfg(table), **STRETCH)
        rows = list(getattr(getattr(ev, "selection", None), "rows", []) or [])
        ids = [str(shown.iloc[i]["analysisId"]) for i in rows if i < len(shown)]
        if multi and len(view):
            more = len(view) > SELECT_ALL_MAX
            if st.checkbox(f"Use all {len(view):,} matching analyses" + (f" (the first {SELECT_ALL_MAX})" if more else ""), key=f"{key}_all",
                           help="Takes every analysis the search and filters show, instead of ticking rows."):
                every = [str(i) for i in view["analysisId"].head(SELECT_ALL_MAX)]
                ids = list(dict.fromkeys(ids + every))
                if more:
                    st.warning(f"{len(view):,} analyses match; only the first {SELECT_ALL_MAX} are used. Narrow the search to choose which.")
    if multi:
        pasted = st.text_input("...or paste analysis IDs (long analysisId, or the short appAnalysisId)", key=f"{key}_paste", placeholder="2889629, 2888000")
        long_ids = set(df["analysisId"].astype(str)) if df is not None and "analysisId" in df else set()
        short = dict(zip(df["appAnalysisId"].astype(str), df["analysisId"].astype(str))) if df is not None and "appAnalysisId" in df else {}
        for i in an.parse_ids(pasted):
            i = short[i] if i not in long_ids and i in short else i
            if i not in ids:
                ids.append(i)
    return ids


# ---------------------------------------------------------------------------------------------- map
CATEGORY_PALETTE = [[11, 37, 69, 210], [47, 109, 181, 210], [200, 67, 75, 210], [42, 157, 143, 210], [181, 101, 29, 210], [109, 89, 122, 210],
                    [138, 155, 181, 210], [224, 161, 0, 210]]


def category_colors(values) -> dict:
    order = pd.Series(list(values)).astype(str).value_counts().index.tolist()
    return {v: CATEGORY_PALETTE[i % len(CATEGORY_PALETTE)] for i, v in enumerate(order)}


def _zoom_for(lat: pd.Series, lon: pd.Series) -> float:
    span = max(float(lat.max() - lat.min()), float(lon.max() - lon.min()), 0.0)
    for limit, z in ((40, 3), (15, 4), (6, 5.5), (2.5, 7), (0.8, 8.5), (0.25, 10), (0.05, 12)):
        if span > limit:
            return z
    return 13


def show_map(df: pd.DataFrame, lat: str, lon: str, color_col: str = "fill_color", radius_col: Optional[str] = None, tooltip: str = "",
             tooltip_cols: Optional[list] = None, height: int = 460, max_points: int = 20000) -> int:
    """Scatter map of rows with usable coordinates (df needs a column of [r, g, b, a] colours). Only the columns named in tooltip_cols are sent
    to the browser, and never more than max_points points (the largest by radius_col). -> points drawn."""
    import pydeck as pdk
    d = df.copy()
    d["_lat"], d["_lon"] = pd.to_numeric(d[lat], errors="coerce"), pd.to_numeric(d[lon], errors="coerce")
    d = d.dropna(subset=["_lat", "_lon"])
    d = d[(d["_lat"].abs() <= 90) & (d["_lon"].abs() <= 180) & ((d["_lat"].abs() > 1e-4) | (d["_lon"].abs() > 1e-4))]
    if d.empty:
        st.info("No rows have valid coordinates to plot.")
        return 0
    if len(d) > max_points:
        st.caption(f"Map shows the {max_points:,} largest of {len(d):,} locations.")
        d = d.assign(_k=pd.to_numeric(d[radius_col], errors="coerce").fillna(0)).nlargest(max_points, "_k") if radius_col else d.head(max_points)
    keep = d[["_lat", "_lon", color_col]].copy()
    for c in (tooltip_cols or []):
        if c in d.columns:
            keep[c] = d[c].astype(str).map(_html.escape)                    # the tooltip is HTML: never pass data through raw
    if radius_col:
        vals = pd.to_numeric(d[radius_col], errors="coerce").fillna(0).clip(lower=0)
        keep["_r"] = 400 + 4000 * (vals / (float(vals.max()) or 1.0)) ** 0.5
        radius_kw = {"get_radius": "_r", "radius_min_pixels": 4, "radius_max_pixels": 28}
    else:
        radius_kw = {"get_radius": 250, "radius_min_pixels": 6, "radius_max_pixels": 18}
    layer = pdk.Layer("ScatterplotLayer", data=keep, get_position="[_lon, _lat]", get_fill_color=color_col, pickable=True, stroked=True,
                      get_line_color=[255, 255, 255], line_width_min_pixels=1, **radius_kw)
    view = pdk.ViewState(latitude=float(d["_lat"].mean()), longitude=float(d["_lon"].mean()), zoom=_zoom_for(d["_lat"], d["_lon"]), pitch=0)
    st.pydeck_chart(pdk.Deck(layers=[layer], initial_view_state=view, map_provider="carto", map_style="light", height=height,
                             tooltip={"html": tooltip, "style": {"backgroundColor": "#14304D", "color": "white"}} if tooltip else None))
    return len(d)
