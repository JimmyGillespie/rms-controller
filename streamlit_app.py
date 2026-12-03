#!/usr/bin/env python
"""RMS Controller - geocode, hazard, import, list, delete, results and PLT / ELT for the RMS / Intelligent Risk Platform, in one app.

Keys come from environment variables (Posit Connect: the Vars tab):  LI_API_KEY, RISKDATA_API_KEY  (and optionally RMS_HOST,
RMS_RESOURCE_GROUP_ID, RC_SAVE_DIR, RC_VERIFY_SSL). No key is shown, logged, saved or exported.

Each screen lives in rmsc/ui/p_*.py and is imported on its own, so a problem in one screen never takes down the others.
"""
import importlib
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import streamlit as st  # noqa: E402

from rmsc import APP_NAME, APP_VERSION  # noqa: E402

st.set_page_config(page_title=APP_NAME, page_icon=":material/travel_explore:", layout="wide", initial_sidebar_state="collapsed")

APP_CSS = """
.stApp, .stApp p, .stApp label, .stApp input, .stApp textarea, .stApp button, .stApp li, .stApp td, .stApp th,
.stApp h1, .stApp h2, .stApp h3, .stApp h4 { font-family: "Segoe UI", -apple-system, "Helvetica Neue", Arial, sans-serif; }
#MainMenu, footer, [data-testid="stDecoration"], [data-testid="stStatusWidget"] { display:none !important; }
header[data-testid="stHeader"] { background: transparent; height: 2.2rem; }
[data-testid="stSidebar"], [data-testid="stSidebarCollapsedControl"], [data-testid="stExpandSidebarButton"] { display:none !important; }
.block-container { max-width: 1320px; padding-top: 1.1rem; padding-bottom: 5rem; }
h1, h2, h3, h4 { letter-spacing: -0.01em; font-weight: 650; }
[data-testid="stWidgetLabel"] p { font-size: .78rem; font-weight: 600; letter-spacing: .02em; opacity: .8; }
[data-testid^="stBaseButton-primary"] { background: #14304D; border: 1px solid #14304D; border-radius: 6px; }
[data-testid^="stBaseButton-primary"] p, [data-testid^="stBaseButton-primary"] span { color: #fff !important; font-weight: 600; }
[data-testid^="stBaseButton-primary"]:hover { background: #1F4A75; border-color: #1F4A75; }
[data-testid^="stBaseButton-primary"]:disabled { background: #E3E7EE; border-color: #E3E7EE; }
[data-testid^="stBaseButton-primary"]:disabled p, [data-testid^="stBaseButton-primary"]:disabled span { color: #7A8497 !important; }
[data-testid^="stBaseButton-secondary"] { border-radius: 6px; border: 1px solid rgba(128,128,128,.4); }
div[data-testid="stExpander"] { border: 1px solid rgba(128,128,128,.25); border-radius: 6px; }
div[data-testid="stExpander"] summary p { font-weight: 600; font-size: .9rem; }
.topbar { display:flex; align-items:baseline; gap:14px; padding: 4px 0 12px; margin-bottom: 10px; border-bottom: 2px solid #14304D; }
.topbar .wm { font-size: 1.5rem; font-weight: 800; letter-spacing: .04em; color: #14304D; }
.topbar .wm i { font-style: normal; color: #B7791F; }
.topbar .sp { flex: 1; } .topbar .ctx { font-size: .78rem; opacity: .6; }
.pg-title { font-size: 1.65rem; font-weight: 650; letter-spacing: -.015em; margin: 8px 0 2px; }
.pg-sub { font-size: .9rem; opacity: .65; margin-bottom: 14px; }
.h-sec { font-size: .74rem; font-weight: 700; letter-spacing: .12em; text-transform: uppercase; opacity: .7; margin: 18px 0 8px; padding-bottom: 5px;
         border-bottom: 1px solid rgba(128,128,128,.25); }
.kpis { display:flex; gap:12px; flex-wrap:wrap; margin: 6px 0 12px; }
.kpi { flex: 1 1 150px; border: 1px solid rgba(128,128,128,.28); border-left: 4px solid #14304D; border-radius: 6px; padding: 8px 12px; }
.kpi .kl { font-size: .68rem; letter-spacing: .08em; text-transform: uppercase; opacity: .65; font-weight: 700; }
.kpi .kv { font-size: 1.35rem; font-weight: 700; line-height: 1.25; } .kpi .kc { font-size: .75rem; opacity: .6; }
.trk { border: 1px solid rgba(128,128,128,.28); border-radius: 8px; padding: 6px 18px; margin: 8px 0 12px; }
.trk-row { display:flex; align-items:center; gap:14px; padding: 10px 0; border-bottom: 1px solid rgba(128,128,128,.14); }
.trk-row:last-child { border-bottom: none; }
.trk-row .dot { width: 14px; height: 14px; border-radius: 50%; border: 2px solid rgba(128,128,128,.5); flex: none; }
.trk-row .lbl { font-weight: 600; min-width: 230px; } .trk-row .det { font-size: .84rem; opacity: .7; }
.trk-row.done .dot { background:#2E7D5B; border-color:#2E7D5B; } .trk-row.fail .dot { background:#B23A48; border-color:#B23A48; }
.trk-row.act .dot { border-color:#1F4A75; animation: pulse 1.6s infinite; } .trk-row.pend .lbl { opacity: .5; }
@keyframes pulse { 0%{box-shadow:0 0 0 0 rgba(31,74,117,.5);} 70%{box-shadow:0 0 0 9px rgba(31,74,117,0);} 100%{box-shadow:0 0 0 0 rgba(31,74,117,0);} }
.legend { font-size:.78rem; opacity:.8; margin: 4px 0 10px; }
.legend span { display:inline-block; width:10px; height:10px; border-radius:50%; margin: 0 5px 0 14px; vertical-align:-1px; }
[data-testid="stProgressBarTrack"] { background-color: rgba(128,128,128,.22) !important; border-radius: 4px; }
[data-testid="stProgressBarTrack"] > div { background-color: #14304D !important; border-radius: 4px; }
"""
st.markdown(f"<style>{APP_CSS}</style>", unsafe_allow_html=True)

PAGES = [("1  Geocoder", "p_geocode"), ("2  Hazards", "p_hazard"), ("3  Import", "p_import"), ("4  EDMs and analyses", "p_lists"), ("5  Bulk delete", "p_delete"),
         ("6  Location AAL", "p_locaal"), ("7  Results", "p_results"), ("8  PLT, ELT, Remetica", "p_plt"), ("9  Saved files", "p_saved")]
LABELS = [p[0] for p in PAGES]
ss = st.session_state

st.markdown(f'<div class="topbar"><div class="wm">RMS<i>.</i>Controller</div><div class="sp"></div><div class="ctx">version {APP_VERSION}</div></div>', unsafe_allow_html=True)

try:
    from rmsc.ui import common as C
    conn = C.connection_panel()
except Exception as exc:                                                      # noqa: BLE001
    if exc.__class__.__module__.startswith("streamlit"):
        raise
    st.error("The app could not start its connection panel.")
    st.code("".join(traceback.format_exception_only(type(exc), exc)) + "\n" + "".join(traceback.format_exc().splitlines(True)[-6:]), language=None)
    st.stop()

if hasattr(st, "segmented_control"):
    pick = st.segmented_control("Screen", LABELS, default=LABELS[0], key="page", label_visibility="collapsed")
else:
    pick = st.radio("Screen", LABELS, horizontal=True, key="page", label_visibility="collapsed")
if pick is None:                                   # clicking the active segment clears it - go back to the last one
    pick = ss.get("_last_page", LABELS[0])
ss["_last_page"] = pick

try:
    mod = importlib.import_module(f"rmsc.ui.{dict(PAGES)[pick]}")
except Exception:                                                             # noqa: BLE001
    st.error(f"The '{pick.strip()}' screen could not be loaded; the other screens are unaffected.")
    st.code("".join(traceback.format_exc().splitlines(True)[-8:]), language=None)
    st.stop()

try:
    mod.render(conn)
except Exception as exc:                                                      # noqa: BLE001
    if exc.__class__.__module__.startswith("streamlit"):
        raise                                                                 # Streamlit's own reruns / stops
    st.error(f"The '{pick.strip()}' screen hit an error. Your inputs are still on screen; nothing was changed in RMS by this error.")
    st.code("".join(traceback.format_exception_only(type(exc), exc)) + "\n" + "".join(traceback.format_exc().splitlines(True)[-10:]), language=None)

C.request_log()
