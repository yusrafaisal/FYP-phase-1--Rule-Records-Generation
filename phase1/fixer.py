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
    if len(before.get("criteria_sets", [])) != len(after.get("criteria_sets", [])):
        problems.append(f"the number of criteria sets changed ({len(before.get('criteria_sets', []))} -> {len(after.get('criteria_sets', []))}); a fix must not add or remove a whole set")
    def dups(raw):
        ds = [norm(str(c.get("description"))) for c in _criteria(raw).values()]
        return len(ds) - len(set(ds))
    if dups(after) > dups(before):
        problems.append("the fix added a criterion whose text already exists in this indication (a duplicate)")
    if any(not (c.get("source") or {}).get("page") for c in _criteria(after).values()):
        problems.append("a criterion has no page after the fix")
    return problems


def propose(doc: Document, ind: Indication, current: dict, feedback: str) -> Proposal:
    before = copy.deepcopy(current)
    system = prompts.build_criteria_prompt(doc.template, ind.text, doc.sha256) + FIX_ADDENDUM
    import json
    user = (f"Indication: {ind.name}\n\nSource text:\n{ind.text}\n\nCurrent draft (JSON):\n{json.dumps(before, ensure_ascii=False)}"
            f"\n\nFeedback to apply:\n{feedback}")
    after = llm.call_json(system, user, stage=f"fix[{ind.name}]")
    note = after.pop("fixer_note", "") or ""
    flags = extractor.ground(after, ind)
    after["indication_id"] = before.get("indication_id", ind.indication_id)
    for cs in after.get("criteria_sets") or []:
        if isinstance(cs, dict):
            cs.pop("indication_id", None)       # the model sometimes copies this key into a criteria set
    problems = check_fix(before, after)
    return Proposal(before, after, diff(before, after), not problems, problems, flags, note)
