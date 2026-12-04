# RMS Controller

One Streamlit workspace for the RMS / Moody's Intelligent Risk Platform jobs that were run from Excel macros and Python scripts.

| Screen | What it does |
|---|---|
| 1 Geocoder | Address -> coordinates (or the reverse) with a precision-coloured map. |
| 2 Hazards | Choose which Location Intelligence hazards to run; shows the request count first. |
| 3 Import | Drop the LOC + ACC CSVs; creates the EDM, imports, verifies counts, optional geocode / hazard, import report. |
| 4 EDMs and analyses | Searchable lists, **newest created first**, downloads in your macro / script layouts. |
| 5 Bulk delete | Analyses or EDMs by name and / or ID, with protection, typed confirmation and read-back. |
| 6 Location AAL | One row per location: address, TIV and an AAL column per peril and perspective. **The map is optional (off by default).** |
| 7 Results | EP curves, statistics, RDS events and top 10 locations by perspective. |
| 8 PLT, ELT, Remetica | The logic of `Get PLT.py`, plus the optional ELT, AAL and settings. |
| 9 Saved files | Everything saved with "Save a copy on the server". |

## API keys
Order used for each key: **1) environment variable** (Posit Connect Vars tab: `LI_API_KEY`, `RISKDATA_API_KEY`) -> **2) your saved key** -> **3) a box to type it in**.
Type a key and press **Save these keys on this server** and it is remembered for you, so you never have to paste it again. **Forget this key** removes it.
* Saved keys are **encrypted** (Fernet) and stored one file per Posit Connect user. Set `RC_KEYS_SECRET` in the Vars tab for stronger protection; without it a key file is kept next to the saved keys, which stops casual reading but not someone who can read the whole folder.
* Keys are never written to logs, exports or saved results, and are only ever shown as a fingerprint (length, first and last 3 characters).
* The Vars-tab variables remain the most secure option.

## Speed
* Big lists are read as **parallel pages** (8 at once); a server that caps the page size is followed, so nothing is skipped.
* The analyses list is **newest created first**, held for everyone using the same key until the server restarts; **Check for new** reads only what is newer (usually one request).
* Location AAL reads the AAL pages of every perspective and the EDM's locations **at the same time**, once per EDM. An EDM's locations are kept for **10 minutes** (per key, never shared between keys); tick **Re-read the EDM locations** after the EDM has changed.
* Tables send at most 5,000 rows to the browser; downloads always have every row.

## Location AAL - if it returns nothing
Press **Test the first analysis**: it runs each step on a small sample and says which one fails. The log has one row per analysis and perspective, including where the EDM's locations came from. Common reasons: a grouped (All Perils) analysis has no location results; the perspective was not saved by the output profile (the log says which do have data); the EDM could not be matched (the log shows the closest EDM names).

## Deploy (Posit Connect, Python 3.11.9)
1. **Deploy the folder that contains `manifest.json` and `requirements.txt` directly** - they must be at the top level of what you upload or push.
2. Run `python tools/check_deploy.py` in that folder first; it fails if anything the manifest lists is missing.
3. Vars tab: `LI_API_KEY`, `RISKDATA_API_KEY` (or save them in the app); optional `RC_KEYS_SECRET`, `RMS_HOST`, `RMS_RESOURCE_GROUP_ID`, `RC_SAVE_DIR`, `RC_VERIFY_SSL`.
4. If you change a file, run `python tools/make_manifest.py` to refresh the manifest.

## Status of testing
Tests run against a **fake RMS** (`tests/`): they show the code behaves as designed for the response shapes it expects, not that the live service behaves that way. Speed figures were measured against that fake with an artificial delay per request.

## Development
```
pip install -r requirements.txt pytest
python -m pytest tests -q
python tools/py311_check.py     # catches Python 3.12-only f-string syntax that fails on 3.11
```
