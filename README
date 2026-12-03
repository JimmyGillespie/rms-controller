# RMS Controller

One Streamlit workspace for the RMS / Moody's Intelligent Risk Platform jobs that were run from Excel macros.

| Screen | What it does |
|---|---|
| 1 Geocoder | Address -> coordinates (or coordinates -> address) with a precision-coloured map. CSV / Excel upload or typed rows. |
| 2 Hazards | Choose which Location Intelligence hazards to run (EQ site hazard, MMI, flood depth, FEMA zone, flood score, CRESTA, ESDB). Shows the request count first; identical requests are sent once. |
| 3 Import | Drop the LOC + ACC CSVs. Checks them, creates the EDM and portfolio, uploads, runs the MRI import, verifies every account / location count against the file, optionally runs geocode and hazard jobs in RMS, and writes an import report (xlsx / json / csv). |
| 4 EDMs and analyses | Every EDM and analysis in the tenant as a searchable list. Downloads include `edm_inventory_*.csv` and `RMS_Analyses_All_*.csv` in the same columns as `Py_GetEDM.txt` and `GetAllAnalysis.txt`. |
| 5 Bulk delete | Analyses **or EDMs**. Select by name and / or ID, review, protect items, confirm by typing `DELETE n`. One `DELETE` per item with the resource-group header (as `Delete_analysis.txt` / `Py_DelEDM.txt`), a few at a time, then a read-back: *deleted* (confirmed gone), *accepted* (queued, not gone yet) or *FAILED*. The in-force analysis is protected by default. |
| 6 Location AAL | One row per location with address, TIV and one AAL column per peril and perspective. |
| 7 Results | EP curves, statistics, RDS events by perspective and the top 10 locations. |
| 8 PLT, ELT, Remetica | The logic of `Get PLT.py`: PLT as RMS returns it, the Remetica input file built from the PLT (losses above 0.01, `eventID = period x 10,000 + eventid`, duplicates removed), `2512_22_AT_<resource>_WS` file names, `PLT_Meta.csv`, the AAL (loss sum / simulation periods) and the analysis settings. Optional ELT in the original columns. Event-ID collisions are reported, and the multiplier is a setting. |
| 9 Saved files | Everything saved with "Save a copy on the server". |

Every result has download buttons and a "Save a copy on the server" button. API keys are never written to disk, logs or exports.

## Deploy (Posit Connect, Python 3.11.9)

1. Upload this folder (the ZIP) as a Streamlit app. `manifest.json` is included and lists every file with its checksum.
2. Vars tab:
   * `LI_API_KEY` - Location Intelligence key (screens 1 and 2)
   * `RISKDATA_API_KEY` - Risk Data key (screens 3 to 8)
   * optional `RMS_RESOURCE_GROUP_ID` (sent with deletes and imports; otherwise the one RMS lists for the key, then the built-in default), `RMS_HOST` (default `api-euw1.rms.com`), `RC_SAVE_DIR` (a folder the app can write to; default `/mnt/from-posit/content/rms-controller`, then `~/.rms_controller/saved`), `RC_VERIFY_SSL` (`0` only if a proxy breaks certificate checks)
3. Open the app, expand **Connection and API keys**, press **Test connections**.

If you change any file, regenerate the manifest: `python tools/make_manifest.py`.

## Status of testing

* Unit and screen tests run against a **fake RMS** (`tests/`). They prove the code behaves as designed for the response shapes it expects. They are **not** evidence about the live service.
* Calls taken from your working scripts and macros: geocode, hazards, EDM / portfolio create, import, geohaz jobs, EP, stats, location AAL, RDS, **PLT** (`riskmodeler/v2/analyses/{id}/plt`), **analysis delete**, **EDM delete**, EDM list and analysis list (100 per page).
* Not yet run live: the Platform ELT call (falls back to the v2 ELT if refused), the post-delete read-back of an EDM (`GET /exposures/{id}`), and the import report's account reconciliation.
* The analyses export layout is checked against a real 120-row sample of your `RMS_Analyses_All` file.

## Development

```
pip install -r requirements.txt pytest
python -m pytest tests -q
python tools/py311_check.py      # catches Python 3.12-only f-string syntax that fails on 3.11
```
