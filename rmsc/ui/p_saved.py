"""9 - Saved files: everything the app has written to the server folder."""
from __future__ import annotations

import streamlit as st

from . import common as C

ss = st.session_state


def render(conn: C.Conn) -> None:
    C.title("Saved files", "Every 'Save a copy on the server' lands here, in a folder per run. Keys are never written.")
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
            st.download_button("Download everything (ZIP)", data=saver.zip_run(r["path"]), file_name=f"{r['run']}.zip", mime="application/zip", key=f"sv_zip_{i}")
            for f in r["files"]:
                data = saver.read(r["path"], f)
                if data is not None:
                    st.download_button(f"Download {f}", data=data, file_name=f, mime=C.MIME.get(f.rsplit(".", 1)[-1], "application/octet-stream"), key=f"sv_{i}_{f}")
    if len(shown) > 60:
        st.caption("Only the newest 60 are listed here; older ones are still in the folder.")
