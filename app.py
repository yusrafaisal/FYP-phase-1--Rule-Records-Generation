"""Chat page: upload PDF -> draft + AI review of EVERY indication -> fix -> versions -> download.
Run:  py -3 -m streamlit run app.py"""
import difflib
import json
import os

import streamlit as st

from phase1 import coordinator, llm, store
from phase1.reader import ROOT

st.set_page_config(page_title="Rule record builder", layout="wide")
S = st.session_state
S.setdefault("draft", None); S.setdefault("chat", []); S.setdefault("auto_review", True); S.setdefault("banner", [])

payers = sorted(p.stem for p in (ROOT / "payer_profiles").glob("*.json"))


def tree_lines(node, depth=0):
    pad = "&nbsp;" * 6 * depth
    t = node.get("node_type")
    if t == "criterion":
        yield f"{pad}• **{node['criterion_type']}**: {node['description']}  *(p.{(node.get('source') or {}).get('page')})*"
    elif t == "select_by":
        yield f"{pad}**SELECT BY {node.get('selector_key')}**"
        for name, b in (node.get("branches") or {}).items():
            yield f"{pad}&nbsp;&nbsp;*{name}:*"
            yield from tree_lines(b, depth + 2)
    else:
        yield f"{pad}**{node.get('operator')}** {node.get('label') or ''}"
        for c in node.get("children") or []:
            yield from tree_lines(c, depth + 1)


def counts(fs):
    return sum(f.severity == "error" for f in fs), sum(f.severity == "warning" for f in fs)


def say(msg):
    S.chat.append(("assistant", msg))


with st.sidebar:
    st.header("1. New draft")
    payer = st.selectbox("Payer", payers)
    drug = st.text_input("Drug name", "")
    cap = st.number_input("Spending cap (USD, this session)", 0.10, 20.0, 1.0, 0.10)
    pdf = st.file_uploader("Policy PDF", type="pdf")
    S["auto_review"] = st.checkbox("AI review automatically (new draft + after every change)", value=S["auto_review"])
    if st.button("Generate draft", disabled=not (pdf and drug), type="primary"):
        os.environ["MAX_SPEND_USD"] = str(cap)
        up = ROOT / "runs" / "uploads"; up.mkdir(parents=True, exist_ok=True)
        path = up / pdf.name; path.write_bytes(pdf.getvalue())
        llm.reset()
        with st.spinner("Reading, extracting, checking, AI review ... (about 2-4 minutes)"):
            S.draft = coordinator.draft(str(path), payer, drug, ai_review=S["auto_review"])
        store.save(S.draft.record, "first draft from the PDF")
        S.chat, S.banner = [], []
    st.caption(f"Spent this session: ${llm.spent():.3f} of ${cap:.2f}")
    if S.draft is not None:
        st.divider()
        st.header("2. Versions")
        vs = store.versions(S.draft.record["record_id"])
        hist = {h["version"]: h["note"] for h in S.draft.record["review"].get("history", [])}
        pick = st.selectbox("Download an earlier version", list(reversed(vs)), key="version_pick",
                            format_func=lambda p: f"{p.stem}  -  {hist.get(int(p.stem[1:]), '')[:60]}")
        if pick is not None:
            st.download_button(f"Download {pick.stem}.json", pick.read_bytes(), file_name=f"{S.draft.record['record_id']}_{pick.stem}.json", key="dl_version")
            if st.button(f"Go back to {pick.stem} (saved as a new version)"):
                S.draft.record = store.load(pick)
                coordinator.recheck_all(S.draft)
                store.save(S.draft.record, f"went back to {pick.stem}")
                S.banner = [f"Went back to {pick.stem}. Free checks re-run; press AI review all to get the reviewer's opinion on it."]
                st.rerun()

def compare_window(old_rec: dict, old_name: str, new_rec: dict):
    """Both JSON files, wide: side by side, or as a text diff."""
    side, text = st.tabs(["Side by side", "Text diff"])
    with side:
        c1, c2 = st.columns(2)
        c1.markdown(f"**{old_name}**")
        c1.json(old_rec, expanded=2)
        c2.markdown("**Current**")
        c2.json(new_rec, expanded=2)
    with text:
        a = json.dumps(old_rec, indent=2, ensure_ascii=False).splitlines()
        b = json.dumps(new_rec, indent=2, ensure_ascii=False).splitlines()
        st.code("\n".join(difflib.unified_diff(a, b, old_name, "current", lineterm="", n=2)) or "No difference.", language="diff")


if S.draft is not None and len(store.versions(S.draft.record["record_id"])) > 1:
    with st.sidebar:
        st.divider()
        st.header("3. Compare versions")
        all_v = list(reversed(store.versions(S.draft.record["record_id"])))
        old_pick = st.selectbox("Compare the current record with", all_v, index=min(1, len(all_v) - 1), key="compare_pick", format_func=lambda p: p.stem)
        old_rec = store.load(old_pick)
        changes = coordinator.compare(old_rec, S.draft.record)
        st.caption(f"Changes since {old_pick.stem}: {len(changes)}")
        st.code("\n".join(changes) or "No difference.", language=None, wrap_lines=True)
        if hasattr(st, "dialog") and st.button("Open both JSON files side by side"):
            st.dialog(f"{old_pick.stem} vs current", width="large")(lambda: compare_window(old_rec, old_pick.stem, S.draft.record))()

d = S.draft
if d is None:
    st.title("Rule record builder")
    st.info("Pick the payer, type the drug name, upload a policy PDF and press Generate draft.")
    st.stop()

rec = d.record
st.title(rec["record_id"])
with st.expander("What the pipeline did"):
    st.code("\n".join(d.log) + "\n\n" + llm.report())
ids = [i["indication_id"] for i in rec["indications"]]
status_of = rec["review"]["indication_status"]

# ---- two buttons, all indications at once (the free checks re-run automatically after every change) ----
def save_version(note):
    store.save(rec, note)


b1, b2 = st.columns(2)
if b1.button("AI review all (model call)"):
    with st.spinner("Reviewer is reading every indication ..."):
        notes = coordinator.ai_review_all(d)
    e = sum(counts(d.findings.get(i, []))[0] for i in ids); w = sum(counts(d.findings.get(i, []))[1] for i in ids)
    S.banner = [f"AI review of the current version done: {e} error(s), {w} warning(s) in total."] + notes
    st.rerun()
S["with_warnings"] = st.checkbox("Also fix warnings (more model calls; warnings are softer opinions)", value=S.get("with_warnings", False))
has_open = any(coordinator.open_issues(d, i, S["with_warnings"]) for i in ids)
if b2.button("Fix until clean (model calls, up to 3 rounds)", disabled=not has_open, type="primary"):
    with st.status("Fixing, saving a new version, reviewing again ...", expanded=True) as status:
        try:
            S.banner = coordinator.auto_fix(d, rounds=3, ai=S["auto_review"], save=save_version, include_warnings=S["with_warnings"], progress=status.write)
            status.update(label="Finished", state="complete")
        except llm.SpendCapExceeded as ex:
            S.banner = [f"Stopped: {ex}"]
            status.update(label="Stopped", state="error")
    S.chat.append(("assistant", "Fix until clean:\n" + "\n".join(S.banner)))
    st.rerun()
with st.expander("Your rules (the fixer and the reviewer must follow these)"):
    st.caption("Decisions you make once, in plain words, so the model stops going back and forth. They are saved with the record.")
    rules_now = st.text_area("Rules", value=rec["review"].get("staff_rules", ""), height=140, label_visibility="collapsed")
    if rules_now != rec["review"].get("staff_rules", ""):
        rec["review"]["staff_rules"] = rules_now
        store.save(rec, "rules for the fixer changed")
        st.rerun()
if S.banner:
    with st.container(border=True):
        st.markdown("**Last action**")
        st.code("\n".join(S.banner), language=None)

# ---- overview ----
st.dataframe([{"indication": i, "status": status_of.get(i), "errors": counts(d.findings.get(i, []))[0], "warnings": counts(d.findings.get(i, []))[1]} for i in ids],
             hide_index=True)

# ---- every indication, criteria on the left, report on the right ----
for iid in ids:
    ind = next(i for i in rec["indications"] if i["indication_id"] == iid)
    fs = d.findings.get(iid, [])
    e, w = counts(fs)
    st.divider()
    st.subheader(f"{ind['indication_name']}   ·   {e} error(s), {w} warning(s)")
    left, right = st.columns([3, 2])
    with left:
        for cs in ind["criteria_sets"]:
            st.caption(f"tier={cs.get('tier')}  phase={cs.get('therapy_phase')}  duration={cs.get('auth_duration_months') or cs.get('auth_duration_unit')}")
            st.markdown("\n\n".join(tree_lines(cs["root"])), unsafe_allow_html=True)
    with right:
        shown = [f for f in fs if f.severity in ("error", "warning")]
        if not shown:
            st.success("No errors or warnings.")
        for f in sorted(shown, key=lambda f: 0 if f.severity == "error" else 1):
            (st.error if f.severity == "error" else st.warning)(f.line())
        notes = [f for f in fs if f.severity == "info"]
        if notes:
            with st.expander(f"{len(notes)} note(s)"):
                for f in notes:
                    st.info(f.line())
        options = ["draft", "in_review", "verified"]
        cur = status_of.get(iid, "draft")
        new = st.selectbox("Status", options, index=options.index(cur), key=f"status_{iid}_{cur}")
        if new != cur:
            status_of[iid] = new
            note = f"{iid} marked {new}"
            if new == "verified" and e:   # allowed: the reviewer decides; the choice is written to the history
                note += f" by the reviewer with {e} open error(s) accepted: " + " | ".join(f.line()[:90] for f in fs if f.severity == "error")
            store.save(rec, note)
            st.rerun()

# ---- chat ----
st.divider()
st.subheader("Tell the fixer what to change")
st.caption("This box asks the model to CHANGE the record; it does not answer questions. The change is applied and saved as a new version at once (go back with the sidebar). If the model says 'all fixed', that is its opinion: only the reports above are checks.")
target = st.selectbox("Apply to", ["All indications (one model call each)"] + ids, key="chat_target")
for who, msg in S.chat:
    st.chat_message(who).write(msg)
text = st.chat_input("What should change?  (a few cents per indication; it is applied and saved as a new version)")
if text:
    st.chat_message("user").write(text)
    S.chat.append(("user", text))
    targets = ids if target.startswith("All") else [target]
    with st.chat_message("assistant"), st.spinner("Fixer is working, then the reviewer ..."):
        try:
            res = coordinator.chat_fix_many(d, targets, text)
            lines, _, _ = coordinator.apply_many(d, res, f"staff feedback ({text[:50]})", S["auto_review"], save_version)
        except llm.SpendCapExceeded as ex:
            lines = [f"Stopped: {ex}"]
    S.banner = lines
    S.chat.append(("assistant", "\n".join(lines)))
    st.rerun()

st.divider()
st.download_button("Download current record JSON", json.dumps(rec, indent=2, ensure_ascii=False), file_name=f"{rec['record_id']}.json")
