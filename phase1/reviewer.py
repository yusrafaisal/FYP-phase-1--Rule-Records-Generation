"""PART 3b - REVIEWER (model): reads the PDF text and the drafted indication side by side and lists what is wrong.
It only POINTS OUT problems (same Finding shape as the code checks, kind starts with "llm_"); it never edits the record.
The fixer repairs what the reviewer lists, when staff say so. Costs one model call per indication."""
from __future__ import annotations

import json

from phase1 import llm
from phase1.extractor import _walk
from phase1.reader import Indication, norm
from phase1.verifier import Finding

MAX_FINDINGS = 8   # my choice: a reviewer that lists everything is noise; it must pick the most important problems

REVIEW_SYSTEM = """You are a strict reviewer of insurance rule records. You get (1) the SOURCE TEXT of one indication from a
payer policy PDF and (2) a DRAFT of that indication as JSON (a tree of criteria). Compare them and list real problems only.

Look for:
- missing_requirement: a requirement, exclusion, age, duration or exception in the source that no criterion covers
- wrong_logic: AND/OR is wrong ("one of the following" = any one; "two of the following" = at least two; "all of" = every one)
- list_type: a closed list ("one of the following", "two of the following", "i.e.") stored as open examples, or an open
  list ("e.g.", "such as") stored as closed. Closed lists belong in required_agents_any_of / required_regimens, open ones in examples.
- wrong_parameter: a number, unit, drug name or time frame that differs from the source
- misplaced: a requirement attached to the wrong benefit (Part B vs Part D, medical vs pharmacy) or the wrong indication
- duplicated_text: a description that repeats text belonging to another criterion, or does not match what its parameters say
- invented: something in the draft that the source text does not say
- wrong_type: criterion_type clearly does not fit the requirement

Rules:
- Report ONLY what the source text supports. Every finding needs "evidence_quote": words copied EXACTLY from the source text.
- Be consistent: judge only what the source text says. Do not ask for a different way of storing something that already
  says the same thing. Prefer to report fewer, certain problems.
- Do not report style, wording preferences, missing ICD-10 codes, or things the source does not mention.
- Do not report a problem that is already correct. If the draft is right, return an empty list.
- A finding must describe something that IS wrong in the draft right now. No reminders, no "make sure", no "check that".
- In "suggestion" use only parameter names that already appear in the draft or in this list: required_agents_any_of,
  required_regimens, examples, excluded_drugs, min_agents_required, qualifying_outcomes, agent_list_is_exhaustive,
  excluded_classes_are_examples, age_years_min. Never invent new parameter names.
- At most 8 findings, most important first. severity "error" = the record would give a wrong coverage decision;
  "warning" = unclear or risky.
Return ONLY: {"findings": [{"criterion_id": "<id from the draft or null>", "category": "<one of the names above>",
 "severity": "error"|"warning", "problem": "<one or two plain sentences>", "evidence_quote": "<exact source words>",
 "suggestion": "<what to change, concretely>"}]}"""


def _strip_sources(node):
    if isinstance(node, dict):
        return {k: _strip_sources(v) for k, v in node.items() if k not in ("source", "source_quote")}
    if isinstance(node, list):
        return [_strip_sources(v) for v in node]
    return node


REPRESENTATION = {"list_type", "duplicated_text", "wrong_type"}   # how something is stored, not whether the coverage decision is right: never an error


def review(ind: Indication, current: dict, rules: str = "", recent: str = "") -> list[Finding]:
    ids = {c.get("criterion_id") for cs in current.get("criteria_sets", []) for c in _walk(cs.get("root") or {})}
    user = f"Indication: {ind.name}\n\nSOURCE TEXT:\n{ind.text}\n\nDRAFT (JSON):\n{json.dumps(_strip_sources(current), ensure_ascii=False)}"
    if rules.strip():
        user += f"\n\nRULES DECIDED BY THE STAFF (the draft may follow them; never report something that follows them):\n{rules.strip()}"
    if recent.strip():
        user += ("\n\nCHANGES ALREADY APPLIED BY THE FIXER TO THIS DRAFT (do not give advice that undoes them, and do not re-raise "
                 f"a problem they resolved):\n{recent.strip()}")
    out = llm.call_json(REVIEW_SYSTEM, user, stage=f"review[{ind.name}]", max_tokens=4000, effort="low")
    items = out.get("findings")
    found, src = [], norm(ind.text)
    for it in (items if isinstance(items, list) else [])[:MAX_FINDINGS]:
        if not isinstance(it, dict) or not it.get("problem"):
            continue
        quote = str(it.get("evidence_quote") or "")
        sev = it.get("severity") if it.get("severity") in ("error", "warning") else "warning"
        problem = str(it["problem"])
        if not quote or norm(quote) not in src:          # a finding that cannot point at the PDF is only a suspicion
            sev = "warning"
            problem += " (the model's quote was not found in the PDF text: check this yourself)"
        if str(it.get("category")) in REPRESENTATION:
            sev = "warning"
        cid = it.get("criterion_id") if it.get("criterion_id") in ids else None
        found.append(Finding("llm_" + str(it.get("category") or "review").replace(" ", "_"), sev, ind.indication_id, cid,
                             problem + (f' PDF says: "{quote[:160]}"' if quote else ""), str(it.get("suggestion") or "")))
    return found
