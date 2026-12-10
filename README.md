# Phase 1: Rule Records Generation
Policy PDF -> draft rule record -> automatic AI review -> fixes (staff feedback or "Fix until clean") -> verified record.
Read `DESIGN.md` first (one page).

## Setup
```
py -3 -m pip install -r requirements.txt
```
Create a file named `.env` next to `app.py` with `OPENAI_API_KEY=...`. It is git-ignored; never commit it.

## Run
```
py -3 -m streamlit run app.py
```
1. In the sidebar pick the payer, type the drug name, set a spending cap, upload the PDF, press **Generate draft**.
2. The page shows every indication: criteria on the left, errors and warnings on the right. The AI review runs by itself.
3. **Fix until clean** lets the fixer and the reviewer work in turns (up to 3 rounds, errors only unless you tick "Also fix warnings").
   Anything the models keep disagreeing on goes into **Your rules**.
4. Type a change in the chat box to fix something by hand. Every change saves a new version; the sidebar dropdown downloads or restores any version.
5. Download the final JSON.

Only **Generate draft**, **AI review all**, **Fix until clean** and the chat box call the model (they cost money). The checks are free.

## Tests (free, no API calls)
```
py -3 -m pytest -q tests
```

## Folders
`phase1/` the pipeline · `payer_profiles/` payer layouts · `samples_rr/` verified examples · `gold_rr/` verified records for scoring ·
`drug-payer_policies/` PDFs · `runs/` saved versions (git-ignored) · `tests/`
