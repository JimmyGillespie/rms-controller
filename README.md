# RMS Controller

One Streamlit workspace for the RMS / Moody's Intelligent Risk Platform jobs that were run from Excel macros and Python scripts.

| Screen | What it does |
|---|---|
| 1 Geocoder | Address -> coordinates (or the reverse) with a precision-coloured map. |
| 2 Hazards | **30 Location Intelligence layers** for the US, Canada and the Caribbean: hazards, risk scores and loss costs. Quick picks, any layer by name, and a request count before anything is sent. |
| 3 Import | Drop the LOC + ACC CSVs; creates the EDM, imports, verifies counts, optional geocode / hazard, import report. |
| 4 EDMs and analyses | Searchable lists, newest created first, downloads in your macro / script layouts. |
| 5 Bulk delete | Analyses or EDMs by name and / or ID, with protection, typed confirmation and read-back. |
| 6 Location AAL | One row per location: address, TIV and an AAL column per peril and perspective. **Join on Location ID or Location Number.** The map is optional. |
| 7 Results | EP curves, statistics, RDS events and top 10 locations by perspective. |
| 8 PLT, ELT, Remetica | The logic of `Get PLT.py`, plus the optional ELT, AAL and settings. |
| 9 Saved files | Everything saved with "Save a copy on the server". |
| 10 Running Analysis | **Start the perils for an EDM or portfolio in RMS**, with the EDM's treaties, and group them afterwards if you want. See below. |

## Running Analysis (screen 10)
Choose an EDM, choose the whole EDM or some portfolios, press **Work out the plan**, check the table of ticks, then **Run**.
* **Perils are ticked for you** from the EDM's policies (what each policy covers). If the policies say nothing, the perils of earlier analyses in that EDM are used. Unreadable policy values are shown, never ignored.
* **What runs:** terrorism, wildfire, winterstorm, hurricane (wind + surge), flood and tornado / severe convective storm on the main portfolios; **earthquake as fire-following only (EQFF) on the `_FF` portfolios**; **storm surge only (SS) on the `_SS` portfolios** - exactly as your AnalysisSettings.xlsx shows.
* **Settings** come from that workbook: model profile per run, output profile 1044, USD (scheme RMS, as-of 2024-04-03, vintage RL24), event rate scheme 0 on the DLM runs. They are in one small table you can change. The four global analysis settings are RMS's documented defaults (they are not in the workbook) and go with the DLM runs only.
* **Treaties:** every valid treaty in the EDM is applied to every analysis (tick box, on by default).
* **Group (option, off by default):** when the analyses are done they are grouped into an All Perils analysis, per layer (a layer's `_FF` and `_SS` portfolios join its group) or per portfolio. Named `<EDM>: PORTFOLIO: <layer>`, like your existing groups.
* **Safe by design:** nothing is sent until you tick the confirmation. A run is saved after every step, so you can close the page and reopen it under "Earlier runs". An analysis RMS accepted is never started a second time, and a refused one can be retried on its own. Analyses that already exist are left unticked.
* The analyses it starts are found again by the job id RMS stamps on them, and their IDs are listed ready to paste into screens 6, 7 and 8.
* Optional Vars: `GROUPING_API_KEY` and `GROUPING_RESOURCE_GROUP_ID` (otherwise the Risk Data key is offered to the Grouping API).

## Location Intelligence layers (screen 2)
Tick layers in the table, or use **Quick pick** (all risk scores, all loss costs, one peril, all Canada, ...). Every layer is one call, `POST /li/<layer>/<version>`.
* **Layers**: earthquake, windstorm / hurricane, severe convective storm, winterstorm and wildfire (US risk score + loss cost each), the US wildfire supplemental hazard, flood (depth, FEMA zone, flood score), building attributes (ESDB), CRESTA, the Canada set (MMI, wildfire hazard, and earthquake / convective storm / winterstorm risk score + loss cost), and the Caribbean earthquake and windstorm risk score + loss cost.
* **Any other layer**: type its code (for example `us_ws_loss_cost/25.0`) under "Another layer". The type (hazard / risk score / loss cost) is read from the name.
* **Every field RMS returns is kept** as a column called `<layer>.<field>`, with the warnings in `<layer>_warnings` and a `<layer>_status` column. A row a layer does not cover (a Canadian layer for a Texas address) is marked SKIPPED and never sent.
* **Try the first N rows** before running a whole list; the request count shows duplicates and skipped rows removed.
* Risk score and loss cost layers use construction, occupancy, year built, stories and the building / contents / BI values if you map those columns (otherwise RMS applies its defaults).

## Location AAL join (screen 6)
* **Location ID** (default): RMS's own ID.
* **Location Number**: the number from your location file. Use it when the analyses were run on a copy of the EDM (so the Location IDs differ), or to line up analyses from different EDMs in one table. A Location Number is only unique inside one account, so a number used more than once is never guessed at: those rows are kept apart and counted in the log.

## API keys
Order used for each key: environment variable (Posit Connect Vars tab: `LI_API_KEY`, `RISKDATA_API_KEY`) -> your saved key -> a box to type it in. **Save these keys on this server** remembers them for you; **Forget this key** removes them. Saved keys are encrypted (Fernet), one file per Posit Connect user; set `RC_KEYS_SECRET` for stronger protection. Keys are never written to logs, exports or saved results.

## Speed
Big lists are read as parallel pages; the analyses list is held between visits and "Check for new" reads only what is newer; an EDM's locations are kept for 10 minutes (per key); tables send at most 5,000 rows to the browser.

## Deploy (Posit Connect, Python 3.11.9)
1. **Deploy the folder that contains `manifest.json` and `requirements.txt` directly** - they must be at the top level of what you upload or push. Run `python tools/check_deploy.py` there first.
2. Vars tab: `LI_API_KEY`, `RISKDATA_API_KEY` (or save them in the app); optional `RC_KEYS_SECRET`, `RMS_HOST`, `RMS_RESOURCE_GROUP_ID`, `RC_SAVE_DIR`, `RC_VERIFY_SSL`.
3. If you change a file, run `python tools/make_manifest.py`.

## Status of testing
Tests run against a **fake RMS** (`tests/`) on pandas 2 and pandas 3: they show the code behaves as designed for the response shapes it expects, not that the live service behaves that way. The layer request shapes follow the RMS developer documentation; the field names in loss cost responses come from RMS at run time. The Running Analysis requests follow the Risk Modeler "Analyze portfolio" and Platform "Create grouping job" documentation; the settings were checked row by row against AnalysisSettings.xlsx (`tests/test_run.py`). Starting an analysis in RMS has not been run against your tenant.

## Development
```
pip install -r requirements.txt pytest
python -m pytest tests -q
python tools/py311_check.py     # catches Python 3.12-only f-string syntax that fails on 3.11
```
