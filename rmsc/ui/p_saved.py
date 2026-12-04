"""9 - Saved files: everything the app has written to the server folder."""
from __future__ import annotations

import streamlit as st

from . import common as C


def render(conn: C.Conn) -> None:
    C.title("Saved files", "Every 'Save a copy on the server' lands here, in a folder per run. API keys are never in these folders.")
    saver = C.get_saver()
    st.caption("Folder(s): " + saver.label)
    if not saver.roots:
        st.error("No writable folder was found. Set RC_SAVE_DIR (Posit Connect: Vars tab) to a folder the app can write to. The download buttons still work.")
        return
    runs = saver.list_runs()
    if not runs:
        st.info("Nothing saved yet.")
        return
    feats = sorted({r["feature"] for r in runs})
    pick = st.multiselect("Show", feats, default=feats, key="sv_feat")
    shown = [r for r in runs if r["feature"] in pick]
    st.caption(f"{len(shown)} saved run(s), newest first")
    for i, r in enumerate(shown[:60]):
        with st.expander(f"{r['run']}  -  {r['feature']}  ({len(r['files'])} file(s))"):
            st.code(r["path"], language=None)
            C.dl_button("Download everything (ZIP)", saver.zip_run(r["path"]), f"{r['run']}.zip", f"sv_zip_{i}", primary=True)
            for f in r["files"]:
                data = saver.read(r["path"], f)
                if data is not None:
                    C.dl_button(f"{f}  ({C.human_size(len(data))})", data, f, f"sv_{i}_{f}")
    if len(shown) > 60:
        st.caption("Only the newest 60 are listed here; older ones are still in the folder.")
