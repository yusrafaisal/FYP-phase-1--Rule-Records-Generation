# Phase 1 design: policy PDF -> verified rule record

**Goal.** Turn a payer policy PDF into a rule record (`rule_record_v2`): an ALL/ANY criteria tree per indication, every
criterion traced to a PDF page. Then check it automatically and let medical staff fix mistakes. Phase 2 reads the record,
so its format does not change.

## The flow
upload PDF -> **draft** -> **automatic AI review** -> staff feedback / "Fix until clean" -> new saved version -> review again -> download.
Every fix saves a new version in `runs/<record_id>/vNNN.json`; the review always looks at the current version.

## The parts (each one small file in `phase1/`)
| File | What it does | Model? |
|------|--------------|--------|
| `reader.py` | PDF -> lines -> indications (each with its own text and page numbers), using the payer profile. Also builds the record-level exclusions from the policy's "not covered" list. | One cheap call to list the indications |
| `extractor.py` | One indication -> criteria tree. The model builds the structure; code then copies the exact PDF wording and page onto every criterion. | Yes |
| `verifier.py` | Free code checks of the tree against the PDF text (missing page, changed wording, invented number, wrong branch, duplicate, empty indication, ...). | No |
| `reviewer.py` | The AI reviewer: one call per indication, returns findings. A finding must quote the PDF; if the quote is not in the PDF it is only a warning. | Yes |
| `fixer.py` | Takes open findings or staff feedback and proposes a change. Guards decide whether it may be applied (see below). | Yes |
| `coordinator.py` | Orchestration: `draft`, `ai_review_all`, `auto_fix` (review -> fix -> review, up to 3 rounds), `accept`, `apply_many`. | No |
| `store.py` | Versions on disk. | No |
| `llm.py` | The ONLY file that talks to OpenAI: cost counter and spending cap (`MAX_SPEND_USD`). | - |
| `prompts.py`, `examples.py` | Prompt text; style examples chosen from `samples_rr/` (a sample built from the same PDF is skipped). | No |
| `schema.py` | The record's data model. | No |
| `score.py` | Compares a generated record with a gold record (for measuring accuracy). | No |

`app.py` is the Streamlit page. It shows all indications at once: criteria on the left, errors and warnings on the right.

## What the fixer may and may not do (`fixer.check_fix`)
A proposal is applied only if it passes all of these: valid schema; indication name unchanged; at least 60% of the old
descriptions survive; every criterion has a page; no new duplicate sentence in the same criteria set and branch; the
number of criteria sets stays the same, except that a missing phase (initial / continuation) may be added. A blocked
proposal is shown with the reason and nothing changes.

## Rules that never break
1. The model does not type policy text. Wording and pages come from the PDF by code; wording that is not in the PDF is flagged.
2. Nothing is invented: no number, code, drug or criterion that is not in the PDF.
3. Every criterion has a page. Exclusions and waivers keep their scope (which indication, which benefit part).
4. No model call without the spending cap in `llm.py`. The API key lives in `.env`, which is never committed.
5. Payer quirks live in `payer_profiles/*.json`. The code only reads what the profile says (for example `section_map`,
   `conditions_list`, `exclusion_section`), and a profile field that no code reads has no effect.

## Staff rules
"Your rules" in the page is free text saved in the record (`review.staff_rules`). The fixer AND the reviewer both receive it,
so they stop contradicting each other (for example: "items under CONDITIONS NOT COVERED are not criteria").

## Folders
- `payer_profiles/` one JSON per payer layout.
- `samples_rr/` verified records, one per payer layout, shown to the model as style examples.
- `gold_rr/` verified records used only to MEASURE accuracy (`score.py`), never put in prompts.
- `drug-payer_policies/` the policy PDFs.
- `runs/` drafts and version history written by the app (git-ignored).
- `tests/` all tests use a fake model, so they cost nothing.

## Known limits
- The reviewer is a model: it is not deterministic and some warnings are noise. Use "Your rules" to settle repeated disagreements.
- Record-level exclusions are built only from the layouts in the Cigna and UHC profiles (a numbered list, or a plain list under a
  "... is unproven and not medically necessary for the treatment of:" sentence). Humana's exclusions are criteria in the tree.
- A page is not reopened after Streamlit restarts; download the version first.
- Not covered by tests with a real model: the fixer's small-answer fast path and the reviewer prompt.
