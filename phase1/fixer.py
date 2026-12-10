"""PART 4 - FIXER: one indication + feedback (from the verifier or from staff) -> a proposed corrected indication.
The model rewrites the draft; code then protects everything the feedback did not ask to change. Nothing is saved here:
the caller shows the diff and decides (the chat page has Accept / Reject)."""
from __future__ import annotations

import copy
from dataclasses import dataclass, field

from phase1 import extractor, llm, prompts
from phase1.reader import Document, Indication, norm
from phase1.schema import Indication as IndicationModel

MIN_PRESERVED = 0.60   # my choice (not from a policy file): at least this share of the old criteria must survive a fix

FIX_ADDENDUM = """

YOU ARE NOW CORRECTING AN EXISTING DRAFT of this indication (given below as JSON), not writing one from scratch.
- Apply ONLY the changes the feedback asks for. Keep every other criterion exactly as it is: same criterion_id, same
  description, same parameters. Return the COMPLETE corrected indication in the same JSON shape.
- Descriptions stay word-for-word the policy text. For any criterion you add or change, include "source_quote" (copied
  exactly from the source text). Criteria you did not touch need no source_quote.
- Never invent a drug, number or requirement that is not in the source text. If the feedback asks for something the
  source text does not support, leave the draft unchanged and say why in "fixer_note"."""


FAST_SYSTEM = """You correct an existing rule-record draft for ONE indication. You get the policy SOURCE TEXT, the draft's criteria
(criterion_id, criterion_type, description, parameters) and FEEDBACK. Return ONLY this JSON:
{"changes": [{"criterion_id": "<an existing id>", "parameters": {<the COMPLETE new parameters object>}, "description": "<only if it must change: exact source words>"}],
 "remove": ["<existing criterion_id>"],
 "needs_structure_change": true or false,
 "fixer_note": "<one sentence>"}
Rules:
- Change ONLY what the feedback asks for. Do not list criteria that stay as they are.
- "parameters" replaces the old parameters completely, so copy every key you keep. Keep the parameter names already used in the draft.
- Never invent a drug, number or requirement that is not in the source text.
- Descriptions are word-for-word source text; change one only to restore the exact source wording.
- If the feedback needs a criterion ADDED, MOVED to another branch or group, or the AND/OR layout changed, return
  {"changes": [], "remove": [], "needs_structure_change": true, "fixer_note": "..."}."""


@dataclass
class Proposal:
    before: dict
    after: dict
    diff: list[str]
    ok: bool
    problems: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    note: str = ""


def _criteria(raw: dict) -> dict[str, dict]:
    return {c.get("criterion_id", f"?{n}"): c for n, c in enumerate(c for cs in raw.get("criteria_sets", []) for c in extractor._walk(cs.get("root") or {}))}


def _shape(node) -> list:
    if not isinstance(node, dict):
        return ["?"]
    t = node.get("node_type")
    if t == "criterion":
        return ["c"]
    br = node.get("branches")
    kids = [_shape(c) for c in node.get("children") or []] + [_shape(b) for b in (br.values() if isinstance(br, dict) else [])]
    return [t, node.get("operator"), kids]


def diff(before: dict, after: dict) -> list[str]:
    b, a, out = _criteria(before), _criteria(after), []
    for cid in a.keys() - b.keys():
        out.append(f"ADDED   {cid}: {str(a[cid].get('description'))[:110]}")
    for cid in b.keys() - a.keys():
        out.append(f"REMOVED {cid}: {str(b[cid].get('description'))[:110]}")
    for cid in a.keys() & b.keys():
        if norm(str(a[cid].get("description"))) != norm(str(b[cid].get("description"))):
            out.append(f"WORDING {cid}: '{str(b[cid].get('description'))[:70]}' -> '{str(a[cid].get('description'))[:70]}'")
        if a[cid].get("parameters") != b[cid].get("parameters"):
            out.append(f"PARAMS  {cid}: parameters changed")
    if len(before.get("criteria_sets", [])) != len(after.get("criteria_sets", [])):
        out.append(f"CRITERIA SETS: {len(before.get('criteria_sets', []))} -> {len(after.get('criteria_sets', []))} (check this is what you wanted)")
    if [_shape(cs.get("root") or {}) for cs in before.get("criteria_sets", [])] != [_shape(cs.get("root") or {}) for cs in after.get("criteria_sets", [])]:
        out.append("STRUCTURE: the AND/OR/branch layout of the tree changed")
    return out


def check_fix(before: dict, after: dict) -> list[str]:
    """Guards. Returns plain-language problems; empty list = safe to offer."""
    problems = []
    try:
        IndicationModel.model_validate(after)
    except Exception as e:
        problems.append(f"result is not a valid indication: {str(e)[:200]}")
    if after.get("indication_name") != before.get("indication_name"):
        problems.append("the indication name changed")
    b = {norm(str(c.get("description"))) for c in _criteria(before).values()}
    a = {norm(str(c.get("description"))) for c in _criteria(after).values()}
    if b and len(b & a) / len(b) < MIN_PRESERVED:
        problems.append(f"only {len(b & a)} of {len(b)} old criteria survive; the fix rewrote too much")
    bp = [cs.get("therapy_phase") for cs in before.get("criteria_sets", [])]
    ap = [cs.get("therapy_phase") for cs in after.get("criteria_sets", [])]
    if len(bp) != len(ap):
        adds_missing_phase = len(ap) > len(bp) and len(set(ap)) == len(ap) and set(bp) <= set(ap)   # e.g. the PDF's Reauthorization set was missing
        if not adds_missing_phase:
            problems.append(f"the number of criteria sets changed ({len(bp)} -> {len(ap)}); a fix may add a phase that is missing (initial/continuation) but must not remove a set or add a second set for the same phase")
    def dups(raw):
        """Same text twice in the SAME place. The same PDF sentence in the Part B branch and the Part D branch is normal."""
        seen = []
        def walk(node, ctx):
            if not isinstance(node, dict):
                return
            if node.get("node_type") == "criterion":
                seen.append((ctx, norm(str(node.get("description")))))
            elif node.get("node_type") == "select_by" and isinstance(node.get("branches"), dict):
                for name, b in node["branches"].items():
                    walk(b, ctx + (name,))
            else:
                for c in node.get("children") or []:
                    walk(c, ctx)
        for n, cs in enumerate(raw.get("criteria_sets", [])):
            walk((cs or {}).get("root"), (n,))          # Initial and Reauthorization sets are different places
        return len(seen) - len(set(seen))
    if dups(after) > dups(before):
        problems.append("the fix added a criterion whose text already exists in the same criteria set and branch (a duplicate)")
    if any(not (c.get("source") or {}).get("page") for c in _criteria(after).values()):
        problems.append("a criterion has no page after the fix")
    return problems


def _fast(ind: Indication, current: dict, feedback: str, rules: str) -> Proposal | None:
    """Small answer (only the criteria that change) instead of the whole indication: several times faster.
    Returns None when it cannot handle the request (structure change, unknown id, malformed answer); the caller then uses the full rewrite."""
    import json
    from phase1.verifier import _remove
    before, after = copy.deepcopy(current), copy.deepcopy(current)
    by_id = {c.get("criterion_id"): c for cs in after.get("criteria_sets", []) for c in extractor._walk(cs.get("root") or {})}
    listing = [{"criterion_id": c.get("criterion_id"), "criterion_type": c.get("criterion_type"), "description": c.get("description"),
                "parameters": c.get("parameters")} for c in by_id.values()]
    user = f"Indication: {ind.name}\n\nSOURCE TEXT:\n{ind.text}\n\nDRAFT CRITERIA:\n{json.dumps(listing, ensure_ascii=False)}\n\nFEEDBACK:\n{feedback}"
    if rules.strip():
        user += f"\n\nRULES DECIDED BY THE STAFF (always follow them):\n{rules.strip()}"
    out = llm.call_json(FAST_SYSTEM, user, stage=f"fix[{ind.name}]", max_tokens=6000, effort="low")
    if out.get("needs_structure_change") or ("changes" not in out and "remove" not in out):
        return None
    changes, remove = out.get("changes") or [], out.get("remove") or []
    if not isinstance(changes, list) or not isinstance(remove, list):
        return None
    if any(not isinstance(ch, dict) or ch.get("criterion_id") not in by_id for ch in changes) or any(r not in by_id for r in remove):
        return None
    for ch in changes:
        c = by_id[ch["criterion_id"]]
        if isinstance(ch.get("parameters"), dict):
            c["parameters"] = ch["parameters"]
        if ch.get("description") and norm(str(ch["description"])) in norm(ind.text):    # a description may only become exact source wording
            c["description"] = ch["description"]
    for rid in remove:
        for cs in after.get("criteria_sets", []):
            _remove(cs.get("root") or {}, by_id[rid])
    problems = check_fix(before, after)
    return Proposal(before, after, diff(before, after), not problems, problems, [], str(out.get("fixer_note") or ""))


def propose(doc: Document, ind: Indication, current: dict, feedback: str, rules: str = "") -> Proposal:
    try:
        fast = _fast(ind, current, feedback, rules)
    except llm.SpendCapExceeded:
        raise
    except Exception:           # a bad small answer must never block the fix: fall back to the full rewrite
        fast = None
    if fast is not None:
        return fast
    before = copy.deepcopy(current)
    system = prompts.build_criteria_prompt(doc.template, ind.text, doc.sha256) + FIX_ADDENDUM
    import json
    user = (f"Indication: {ind.name}\n\nSource text:\n{ind.text}\n\nCurrent draft (JSON):\n{json.dumps(before, ensure_ascii=False)}"
            f"\n\nFeedback to apply:\n{feedback}")
    if rules.strip():
        user += f"\n\nRULES DECIDED BY THE STAFF (always follow them, they override your own preferences):\n{rules.strip()}"
    after = llm.call_json(system, user, stage=f"fix[{ind.name}]", effort="low")
    note = after.pop("fixer_note", "") or ""
    flags = extractor.ground(after, ind)
    after["indication_id"] = before.get("indication_id", ind.indication_id)
    for cs in after.get("criteria_sets") or []:
        if isinstance(cs, dict):
            cs.pop("indication_id", None)       # the model sometimes copies this key into a criteria set
    problems = check_fix(before, after)
    return Proposal(before, after, diff(before, after), not problems, problems, flags, note)
