"""Settings helpers and reference data. No Streamlit and no network in here."""
from __future__ import annotations

import os
import re

DEFAULT_HOST = "api-euw1.rms.com"

# Speed settings
WORKERS = 8                        # pages read in parallel for one list
ANALYSIS_PAGE = 1000               # asked for first; a 400 drops it to 100, and a server that caps the size is followed
LOCATION_PAGE = 1000
SORT_CANDIDATES = ["runDate=DESC", "createDate DESC"]     # the first is what your VBA sends
DISPLAY_ROWS = 5000                # most rows ever sent to the browser for one table (downloads always have every row)
LOCATION_CACHE_MINUTES = 10        # an EDM's location details are reused between runs for this long (0 = never)
LOCATION_CACHE_MAX_ROWS = 400_000
# The resource group your working delete / import scripts send (an ID, not a secret). Used only when RMS_RESOURCE_GROUP_ID is not set and
# RMS cannot list one for the key.
DEFAULT_RESOURCE_GROUP_ID = "ff59ac00-c02f-4bb8-b37a-f4a9034c8ff5"

# PLT / Remetica (from Get PLT.py)
PLT_PAGE_SIZE = 25000
PLT_DEFAULT_PERSPECTIVE = "RL"
REMETICA_MIN_LOSS = 0.01
REMETICA_EVENT_MULTIPLIER = 10_000
PLT_FILE_PREFIX = "2512_22_AT"
PLT_FILE_SUFFIX = "WS"
# appAnalysisId -> resource name, as listed in Get PLT.py (editable in the app)
PLT_BUILTIN_NAMES = {
    "58827": "ABR_Portfolio", "58826": "ComAuto_Programs", "58825": "ComAuto", "58824": "Property_ES_GBA",
    "58823": "Prop_ES_Brokerage", "58822": "Property", "58821": "Property_Programs", "58820": "Property_Niche",
    "58819": "Property_Prog_DU", "58818": "Prop_ES_Treaty",
}

# Defaults confirmed in the existing quote-desk app (Controls block of the source workbook).
GEOHAZ_DEFAULTS = {"engine_type": "RL", "engine_version": "25.0", "hazard_layer": "earthquake", "currency": "USD"}

# The in-force portfolio analysis is protected from bulk delete by default (short app ID and long analysis ID).
DEFAULT_PROTECTED_IDS = {"65418", "2667825"}
DEFAULT_PROTECTED_NAMES = {"EQShake_SL_AmTrustDIC"}

PERSPECTIVES = [
    ("GU", "Ground up", "Before any policy terms."),
    ("GR", "Gross", "After the policy / layer terms."),
    ("RL", "Retained", "After reinsurance, where RMS returned it."),
]
PERSPECTIVE_CODES = [p[0] for p in PERSPECTIVES]

RP_LIST = [10000, 5000, 1000, 500, 250, 200, 100, 50, 25, 10, 5, 2]
RP_PROBABILITY = {10000: 0.0001, 5000: 0.0002, 1000: 0.001, 500: 0.002, 250: 0.004, 200: 0.005,
                  100: 0.01, 50: 0.02, 25: 0.04, 10: 0.1, 5: 0.2, 2: 0.5}
KEY_RPS = [2, 5, 10, 25, 50, 100, 200, 250, 500, 1000, 5000, 10000]

EXPOSURE_TYPE_PORTFOLIO = 8017      # riskmodeler/v2 ELT (RDS) exposureType

# RDS events (name by event id) - the built-in set from the existing quote-desk app.
BUILTIN_EVENTS = {
    "2874165": "North East Windstorm", "2867710": "Carolinas Windstorm", "2848918": "Gulf of Mexico Windstorm",
    "2865409": "Miami-Dade Windstorm", "2869298": "Pinellas Windstorm", "15022534": "Los Angeles EQ",
    "15006191": "San Francisco EQ", "15355285": "New Madrid RDS EQ", "15631361": "PNW/BC EQ 100yr",
    "15631695": "PNW/BC EQ 250yr", "15623863": "PNW/BC EQ 500yr", "15669240": "Quebec EQ 100yr",
    "15675523": "Quebec EQ 250yr", "15666680": "Quebec EQ 500yr",
}

US_STATES = [
    ("AK", "Alaska"), ("AL", "Alabama"), ("AR", "Arkansas"), ("AZ", "Arizona"), ("CA", "California"),
    ("CO", "Colorado"), ("CT", "Connecticut"), ("DC", "District of Columbia"), ("DE", "Delaware"),
    ("FL", "Florida"), ("GA", "Georgia"), ("HI", "Hawaii"), ("IA", "Iowa"), ("ID", "Idaho"),
    ("IL", "Illinois"), ("IN", "Indiana"), ("KS", "Kansas"), ("KY", "Kentucky"), ("LA", "Louisiana"),
    ("MA", "Massachusetts"), ("MD", "Maryland"), ("ME", "Maine"), ("MI", "Michigan"), ("MN", "Minnesota"),
    ("MO", "Missouri"), ("MS", "Mississippi"), ("MT", "Montana"), ("NC", "North Carolina"),
    ("ND", "North Dakota"), ("NE", "Nebraska"), ("NH", "New Hampshire"), ("NJ", "New Jersey"),
    ("NM", "New Mexico"), ("NV", "Nevada"), ("NY", "New York"), ("OH", "Ohio"), ("OK", "Oklahoma"),
    ("OR", "Oregon"), ("PA", "Pennsylvania"), ("RI", "Rhode Island"), ("SC", "South Carolina"),
    ("SD", "South Dakota"), ("TN", "Tennessee"), ("TX", "Texas"), ("UT", "Utah"), ("VA", "Virginia"),
    ("VT", "Vermont"), ("WA", "Washington"), ("WI", "Wisconsin"), ("WV", "West Virginia"), ("WY", "Wyoming"),
]
STATE_CODE_TO_NAME = {c: n for c, n in US_STATES}
STATE_NAME_TO_CODE = {n.upper(): c for c, n in US_STATES}

RESOLUTION_LABELS = {
    0: "None", 1: "Coordinate", 2: "Parcel", 3: "Street Block", 4: "Street Name", 5: "Postcode",
    6: "City District", 7: "City", 8: "District", 9: "County", 10: "State", 11: "Accumulation Zone",
    12: "Multiple", 13: "User Defined", 14: "Country",
}
COARSE_RESOLUTION_FROM = 5          # Postcode or coarser = low-precision geocode

# RGBA marker colour by geocode precision (lower code = more precise).
RESOLUTION_COLOR = {
    1: [34, 139, 34, 200], 2: [34, 139, 34, 200], 3: [102, 189, 60, 200], 4: [154, 205, 50, 200],
    5: [255, 193, 7, 200], 6: [255, 152, 0, 200], 7: [255, 152, 0, 200], 8: [255, 87, 34, 200],
    9: [220, 53, 69, 200], 10: [178, 34, 52, 200], 11: [178, 34, 52, 200], 12: [128, 0, 128, 200],
    13: [128, 128, 128, 200], 14: [96, 96, 96, 200], 0: [96, 96, 96, 200],
}
RESOLUTION_COLOR_ERROR = [214, 39, 40, 220]


def resolution_color(code, ok=True):
    if not ok:
        return RESOLUTION_COLOR_ERROR
    try:
        return RESOLUTION_COLOR.get(int(code), RESOLUTION_COLOR[0])
    except (TypeError, ValueError):
        return RESOLUTION_COLOR[0]


def clean_key(k) -> str:
    """Tidy a pasted key: invisible characters, quotes, a leading 'Authorization:' / 'Bearer ', and any whitespace."""
    k = re.sub("[\u200b-\u200f\u2060\ufeff\u00a0]", "", str(k or ""))
    k = k.strip().strip("\"'`").strip()
    k = re.sub(r"^authorization\s*:\s*", "", k, flags=re.I)
    k = re.sub(r"^bearer\s+", "", k, flags=re.I)
    return re.sub(r"\s+", "", k)


def fingerprint(k: str) -> str:
    """Describe a key without revealing it."""
    k = clean_key(k)
    return f"{len(k)} characters, starts '{k[:3]}', ends '{k[-3:]}'" if len(k) >= 8 else f"{len(k)} characters"


def env_lookup(name: str):
    """(value, where) from the environment; the variable name is matched ignoring upper / lower case."""
    v = os.environ.get(name)
    if v not in (None, ""):
        return str(v), "env"
    for k, val in os.environ.items():
        if k.upper() == name.upper() and val:
            return val, "env"
    return "", ""


def redact(text: str, *keys: str) -> str:
    """Remove any API key that might appear in an error message or log line."""
    out = str(text or "")
    for k in keys:
        k = clean_key(k)
        if len(k) >= 8:
            out = out.replace(k, "***")
    return out
