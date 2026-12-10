"""Command-line draft (no web page):  py -3 draft.py PDF PAYER DRUG   -> prints the log and the report, saves runs/<record_id>/v001.json"""
import sys

from phase1 import coordinator, llm, store

pdf, payer, drug = sys.argv[1:4]
d = coordinator.draft(pdf, payer, drug)
print("\n".join(d.log))
for iid, fs in d.findings.items():
    print(f"\n== {iid}: {len([f for f in fs if f.severity == 'error'])} error(s), {len([f for f in fs if f.severity == 'warning'])} warning(s)")
    for f in fs:
        if f.severity != "info":
            print("  " + f.line()[:240])
print("\nsaved:", store.save(d.record, "first draft from the PDF"))
print(llm.report())
