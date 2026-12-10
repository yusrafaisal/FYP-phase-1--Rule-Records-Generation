"""Scores a generated record against a gold record. Used by tests/test_gold.py and the demo.
Matching is by wording (criterion ids differ between runs): a gold criterion is 'found' when some generated criterion's
description is >= 0.90 similar."""
from __future__ import annotations

from difflib import SequenceMatcher

from phase1.extractor import _walk
from phase1.reader import norm


def criteria(indication: dict) -> list[dict]:
    return [c for cs in indication["criteria_sets"] for c in _walk(cs["root"])]


def _match_indication(gold_ind: dict, generated: dict) -> dict | None:
    """The generated indication with the most similar name (the same sentence can appear in several indications)."""
    best = max(generated["indications"], key=lambda i: SequenceMatcher(None, norm(i["indication_name"]), norm(gold_ind["indication_name"])).ratio(), default=None)
    ok = best and SequenceMatcher(None, norm(best["indication_name"]), norm(gold_ind["indication_name"])).ratio() >= 0.6
    return best if ok else None


def score(generated: dict, gold: dict) -> dict:
    total = generated_total = found = same_page = 0
    for gi in gold["indications"]:
        gold_c = criteria(gi)
        total += len(gold_c)
        match = _match_indication(gi, generated)
        gen_c = criteria(match) if match else []
        generated_total += len(gen_c)
        for gc in gold_c:
            best = max(gen_c, key=lambda c: SequenceMatcher(None, norm(c["description"]), norm(gc["description"])).ratio(), default=None)
            if best and SequenceMatcher(None, norm(best["description"]), norm(gc["description"])).ratio() >= 0.90:
                found += 1
                same_page += (best["source"]["page"] == gc["source"]["page"])
    return {"gold_criteria": total, "generated_criteria": generated_total, "found": found, "page_agrees": same_page,
            "recall": round(found / total, 3) if total else None, "extra": max(generated_total - found, 0)}
