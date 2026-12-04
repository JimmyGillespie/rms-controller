"""Searching the analyses and EDM lists. Pure pandas: no Streamlit, no RMS.

One box, a few simple rules (SYNTAX_HELP below is shown on screen and every example in it is tested):

    quote flood        both words (AND), looked for in the name, EDM, peril, user and ID
    Quote*   *Main     * or %  = any characters, ?  = one character.  A word with a wildcard must match the WHOLE value, as in SQL LIKE:
    *Main*  Q*1          Quote* starts with Quote, *Main ends with Main, *Main* contains Main
    "US County"        a phrase with spaces in it (wildcards still work inside quotes: "Quote_?: *Main")
    -test              NOT: leave out anything that contains test
    flood|wind         either word (OR);   a OR b   either side
    name:quote         look in one field only: name edm peril user id engine status portfolio profile created
    id:2889629         an ID - the whole ID, not part of a longer one
    created:06/03/2026 a created date (day/month/year), or 2026-03 / 03/2026 for a month

The 'match' choice (contains, starts with, ends with, exact, regex) applies to every word that has no wildcard.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

import pandas as pd

MODES = ["contains", "starts with", "ends with", "exact", "regex"]
WILDCARD_CHARS = "*%?"

# field name (as typed) -> the columns it looks in
ANALYSIS_FIELDS = {"name": ["analysisName"], "edm": ["exposureName"], "peril": ["peril", "perilCode"], "user": ["username"], "id": ["analysisId", "appAnalysisId"],
                   "engine": ["engineType"], "status": ["analysisStatus"], "portfolio": ["exposureResourceName"], "profile": ["modelProfile.name"],
                   "created": ["createDate"]}
ANALYSIS_DEFAULT = ["analysisName", "exposureName", "peril", "username", "analysisId", "appAnalysisId"]
EDM_FIELDS = {"name": ["exposureName"], "id": ["exposureId"], "server": ["serverId"], "created": ["createdAt"]}
EDM_DEFAULT = ["exposureName", "exposureId"]
ALIASES = {"n": "name", "analysis": "name", "exposure": "edm", "e": "edm", "p": "peril", "u": "user", "username": "user", "i": "id", "state": "status",
           "port": "portfolio", "modelprofile": "profile", "date": "created", "createdat": "created", "serverid": "server"}
SORTS = {"newest": "Newest created first", "oldest": "Oldest created first", "name": "Name A to Z", "edm": "EDM A to Z", "id": "Analysis ID, highest first"}

SYNTAX_HELP = """**Search words**
- `quote flood` - both words (AND)
- `"US County"` - a phrase with spaces in it (wildcards work inside quotes too)
- `-test` - leave out anything containing *test*
- `flood|wind` or `flood OR wind` - either

**Wildcards** (like SQL `LIKE`): `*` or `%` = any characters, `?` = one character. A word with a wildcard must match the *whole* value:
- `Quote*` starts with Quote, `*Main` ends with Main, `*Main*` contains Main, `Q*1` starts with Q and ends with 1

**Look in one field**: `name:` `edm:` `peril:` `user:` `id:` `engine:` `status:` `portfolio:` `profile:` `created:`
- `edm:Prop* peril:flood|wind -user:jim`
- `id:2889629` - that ID exactly
- `created:06/03/2026` - a day (day/month/year); `created:03/2026` - a month

The **Match** choice (contains, starts with, ends with, exact, regex) applies to every word without a wildcard."""

EXAMPLES = ["quote flood", '"US County"', "-test", "flood|wind", "flood OR wind", "Quote*", "*Main", "*Main*", "Q*1", "Test_?", "edm:Prop* peril:flood|wind -user:jim",
            "id:2889629", "created:06/03/2026", "created:03/2026", "name:quote -peril:earthquake"]


class QueryError(ValueError):
    """The search could not be understood (for example a regular expression that is not valid)."""


@dataclass
class Term:
    values: list            # alternatives (a|b): any of them
    field: str              # canonical field name, or '' for 'look everywhere'
    negate: bool
    quoted: bool
    mode: str               # how the plain words are matched
    patterns: list = field(default_factory=list)   # regular expressions, one per value
    wildcard: list = field(default_factory=list)   # True where the value used a wildcard


@dataclass
class Query:
    text: str
    mode: str
    branches: list = field(default_factory=list)   # OR of ANDs: list of list of Term
    error: str = ""
    notes: list = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not self.branches

    def describe(self) -> str:
        """The search in words, for the line under the box: name contains 'quote' and NOT user contains 'jim'."""
        if self.error:
            return self.error
        if not self.branches:
            return "everything"
        verb = {"contains": "contains", "starts with": "starts with", "ends with": "ends with", "exact": "is", "regex": "matches"}

        def one(t: Term) -> str:
            parts = []
            for v, w in zip(t.values, t.wildcard):
                parts.append(f"is like '{v}'" if w else f"{verb[t.mode]} '{v}'")
            where = t.field or "anything"
            return ("NOT " if t.negate else "") + f"{where} " + " or ".join(parts)

        return "  OR  ".join(" and ".join(one(t) for t in b) for b in self.branches)


# ---------------------------------------------------------------------------------------------- parsing
_TOKEN = re.compile(r'-?(?:[A-Za-z]+:)?"[^"]*"|\S+')
_FIELD = re.compile(r"^([A-Za-z]+):(.+)$", re.S)


def canonical_field(word: str, fields: dict) -> str:
    w = (word or "").lower()
    w = ALIASES.get(w, w)
    return w if w in fields else ""


def _created_value(v: str) -> str:
    """06/03/2026 -> 2026-03-06 ; 03/2026 -> 2026-03 (RMS dates are year-first)."""
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", v)
    if m:
        return f"{m.group(3)}-{int(m.group(2)):02d}-{int(m.group(1)):02d}"
    m = re.fullmatch(r"(\d{1,2})/(\d{4})", v)
    if m:
        return f"{m.group(2)}-{int(m.group(1)):02d}"
    return v


def _pattern(value: str, mode: str) -> tuple:
    """-> (regular expression, used a wildcard)."""
    if mode == "regex":
        try:
            re.compile(value, re.I)
        except re.error as exc:
            raise QueryError(f"'{value}' is not a valid pattern ({exc}). In regex mode every word is a regular expression.") from None
        return value, False
    if any(c in value for c in WILDCARD_CHARS):
        body = "".join(".*" if c in "*%" else "." if c == "?" else re.escape(c) for c in re.sub(r"[*%]+", "*", value))
        return "^" + body + "$", True
    e = re.escape(value)
    return {"contains": e, "starts with": "^" + e, "ends with": e + "$", "exact": "^" + e + "$"}[mode], False


def _term(token: str, mode: str, fields: dict) -> Optional[Term]:
    t, neg = token, False
    if t.startswith("-") and len(t) > 1:
        neg, t = True, t[1:]
    fld = ""
    m = _FIELD.match(t)
    if m and canonical_field(m.group(1), fields):
        fld, t = canonical_field(m.group(1), fields), m.group(2)
    quoted = len(t) >= 2 and t.startswith('"') and t.endswith('"')
    if quoted:
        t = t[1:-1]
    if not t.strip():
        return None
    values = [v for v in t.split("|") if v.strip()] if (not quoted and mode != "regex" and "|" in t) else [t]
    if not values:
        return None
    eff = mode
    if fld == "id" and mode != "regex" and not any(c in v for v in values for c in WILDCARD_CHARS):
        eff = "exact"                                   # an ID means that ID, not every ID that contains those digits
    if fld == "created":                                 # a date is looked for inside the ISO text RMS stores, whatever the match mode
        values, eff = [_created_value(v) for v in values], "contains"
    term = Term(values=values, field=fld, negate=neg, quoted=quoted, mode=eff)
    for v in values:
        pat, wild = _pattern(v, eff)
        term.patterns.append(pat)
        term.wildcard.append(wild)
    return term


def parse_query(text: str, mode: str = "contains", fields: Optional[dict] = None) -> Query:
    """Text typed in the search box -> Query. A bad pattern gives Query.error (and no filtering) instead of an exception."""
    fields = fields or ANALYSIS_FIELDS
    mode = mode if mode in MODES else "contains"
    q = Query(text=text or "", mode=mode)
    branches, cur = [], []
    try:
        for tok in _TOKEN.findall(text or ""):
            if tok in ("OR", "|"):
                if cur:
                    branches.append(cur)
                cur = []
                continue
            term = _term(tok, mode, fields)
            if term is not None:
                cur.append(term)
        if cur:
            branches.append(cur)
    except QueryError as exc:
        q.error = str(exc)
        return q
    q.branches = branches
    return q


# ---------------------------------------------------------------------------------------------- matching
def _text(df: pd.DataFrame, col: str) -> pd.Series:
    """A column as plain text. Missing values are '' (never 'nan'); whole numbers have no '.0'."""
    if col == "createDate" and col not in df.columns and "created" in df.columns:
        return df["created"].dt.strftime("%Y-%m-%dT%H:%M:%S").fillna("")
    s = df[col]
    if pd.api.types.is_float_dtype(s):
        return s.map(lambda v: "" if v != v else (str(int(v)) if float(v).is_integer() else str(v)))
    return s.where(s.notna(), "").astype(str)


def query_mask(df: pd.DataFrame, q: Query, fields: Optional[dict] = None, default_cols: Optional[list] = None) -> pd.Series:
    """Rows that match. An empty or invalid query matches every row."""
    fields = fields or ANALYSIS_FIELDS
    default_cols = default_cols or ANALYSIS_DEFAULT
    ones = pd.Series(True, index=df.index)
    if q.error or not q.branches:
        return ones
    cache = {}

    def text(col):
        if col not in cache:
            cache[col] = _text(df, col)
        return cache[col]

    out = None
    for branch in q.branches:
        m = ones.copy()
        for term in branch:
            cols = [c for c in (fields[term.field] if term.field else default_cols) if c in df.columns or (c == "createDate" and "created" in df.columns)]
            if term.field and not cols:
                note = f"There is no '{term.field}' column in this list, so '{term.field}:' matches nothing."
                if note not in q.notes:
                    q.notes.append(note)
            hit = pd.Series(False, index=df.index)
            for pat in term.patterns:
                for c in cols:
                    hit |= text(c).str.contains(pat, case=False, regex=True)
            m &= ~hit if term.negate else hit
        out = m if out is None else (out | m)
    return out


def search_frame(df: pd.DataFrame, text: str, mode: str = "contains", fields: Optional[dict] = None, default_cols: Optional[list] = None) -> tuple:
    """-> (matching rows, Query). Rows keep their order."""
    fields = fields or ANALYSIS_FIELDS
    q = parse_query(text, mode, fields)
    if df is None or df.empty or q.empty or q.error:
        return df, q
    return df[query_mask(df, q, fields, default_cols)], q


def search_edms(df: pd.DataFrame, text: str, mode: str = "contains") -> tuple:
    return search_frame(df, text, mode, EDM_FIELDS, EDM_DEFAULT)


def text_mask(series: pd.Series, terms, mode: str = "contains") -> pd.Series:
    """Rows whose text matches ANY of the terms (for 'one name per line' boxes). Wildcards work in every mode. Raises QueryError on a bad pattern."""
    out = pd.Series(False, index=series.index)
    text = series.where(series.notna(), "").astype(str)
    mode = mode if mode in MODES else "contains"
    for t in terms or []:
        if str(t).strip():
            pat, _wild = _pattern(str(t).strip(), mode)
            out |= text.str.contains(pat, case=False, regex=True)
    return out


# ---------------------------------------------------------------------------------------------- filters and sorting for the analyses list
def _is_group(df: pd.DataFrame) -> pd.Series:
    return df["isGroup"].astype(str).str.lower().eq("true") if "isGroup" in df.columns else pd.Series(False, index=df.index)


def options(df: pd.DataFrame, col: str) -> list:
    """The values to offer in a filter: sorted, no blanks."""
    if df is None or df.empty or col not in df.columns:
        return []
    vals = {str(v).strip() for v in df[col].dropna()}
    return sorted((v for v in vals if v and v.lower() != "nan"), key=str.lower)


def facets(df: pd.DataFrame) -> dict:
    return {"edms": options(df, "exposureName"), "perils": options(df, "peril"), "users": options(df, "username"), "statuses": options(df, "analysisStatus"),
            "engines": options(df, "engineType")}


def sort_analyses(df: pd.DataFrame, how: str = "newest") -> pd.DataFrame:
    if df is None or df.empty or how not in SORTS:
        return df
    num = pd.to_numeric(df["analysisId"], errors="coerce") if "analysisId" in df.columns else pd.Series(0, index=df.index)
    low = lambda c: df[c].astype(str).str.lower() if c in df.columns else pd.Series("", index=df.index)       # noqa: E731
    if how in ("newest", "oldest") and "created" in df.columns:
        asc = how == "oldest"
        return df.assign(_n=num).sort_values(["created", "_n"], ascending=[asc, asc], na_position="last", kind="mergesort").drop(columns="_n")
    if how == "id":
        return df.assign(_n=num).sort_values("_n", ascending=False, na_position="last", kind="mergesort").drop(columns="_n")
    if how == "name":
        return df.assign(_k=low("analysisName")).sort_values("_k", kind="mergesort").drop(columns="_k")
    if how == "edm":
        return df.assign(_k=low("exposureName"), _k2=low("analysisName")).sort_values(["_k", "_k2"], kind="mergesort").drop(columns=["_k", "_k2"])
    return df


def filter_analyses(df: pd.DataFrame, text: str = "", mode: str = "contains", *, edms=(), perils=(), users=(), statuses=(), engines=(), kind: str = "all",
                    created_from=None, created_to=None, sort: str = "newest") -> tuple:
    """Search box + column filters + sort for the analyses list. -> (rows, Query).
    kind: 'all' | 'single' (no groups) | 'groups'.  created_from / created_to: dates, both ends included."""
    if df is None or df.empty:
        return df, parse_query(text, mode)
    out, q = search_frame(df, text, mode)
    for col, wanted in (("exposureName", edms), ("peril", perils), ("username", users), ("analysisStatus", statuses), ("engineType", engines)):
        if wanted and col in out.columns:
            out = out[out[col].astype(str).isin([str(w) for w in wanted])]
    if kind in ("single", "groups"):
        grp = _is_group(out)
        out = out[~grp] if kind == "single" else out[grp]
    if (created_from is not None or created_to is not None) and "created" in out.columns:
        if created_from is not None:
            out = out[out["created"] >= pd.Timestamp(created_from)]
        if created_to is not None:
            out = out[out["created"] < pd.Timestamp(created_to) + pd.Timedelta(days=1)]
    return sort_analyses(out, sort), q
