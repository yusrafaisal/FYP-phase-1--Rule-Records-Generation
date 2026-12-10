# Phase 1 design: policy PDF -> verified rule record (one page)

**Goal.** Turn any payer policy PDF into a rule record (ALL/ANY criteria tree, every criterion traced to a PDF page),
then let medical staff fix mistakes by chatting. Phase 2 reads the record, so the record format does NOT change (`rule_record_v2`).

## The five parts (fixed order, each is one small file in `phase1/`)
| # | File | What it does | Uses the model? |
|---|------|--------------|-----------------|
| 1 | `reader.py` | PDF -> pages -> sections -> list of indications, each with its own text and page numbers. Uses the payer profile. | Only one cheap call to list indications when the layout is unknown |
| 2 | `extractor.py` | One indication at a time -> criteria tree. The model returns quotes/ids, code copies the exact PDF text and page. | Yes |
| 3 | `verifier.py` | Maps the record back onto the PDF. Reports what is missing, changed, invented or logically odd. Free code checks first, optional model second look. | Optional |
| 4 | `fixer.py` | Takes the record plus a report line or staff feedback. Changes only the named nodes, shows a before/after diff, saves a new version. | Yes |
| 5 | `coordinator.py` | The "agent on top". Runs 1 -> 2 -> 3, auto-fixes mechanical findings, then hands over to the chat. Routes chat messages to the fixer. | No (plain code) |

`app.py` is the chat page (Streamlit). `llm.py` is the ONLY file that talks to OpenAI (cost counter, spending cap).

## Rules that never break
1. The model never retypes policy text. Descriptions and pages come from the PDF by code.
2. Nothing is invented: no number, code, drug or criterion that is not in the PDF.
3. Every criterion has a page. Every exclusion/waiver keeps its scope (which indication, which benefit part).
4. The fixer may touch only the nodes it was asked about. Everything else is compared before/after and must be identical.
5. No model call without the spending cap in `llm.py`.
6. Payer quirks live in `payer_profiles/*.json`, never in Python.

## Data folders
- `gold/` all human-verified records (used only to MEASURE accuracy, never put in prompts)
- `samples/` 4-6 records only, one per payer layout (shown to the model as style examples)
- `runs/` drafts and version history written by the app (git-ignored)

## Day plan
- Day 1: `llm.py`, `reader.py`, `extractor.py`, `tests/test_gold.py` (score a draft against `gold/`).
- Day 2: `verifier.py`, `fixer.py`, `coordinator.py`, `app.py`.
- Day 3: run every PDF, fix weak spots, README + demo script.
