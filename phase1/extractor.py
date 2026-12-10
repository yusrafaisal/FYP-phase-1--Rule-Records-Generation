"""PART 2 - EXTRACTOR: one indication -> criteria tree. The model builds the structure; CODE then copies the exact PDF
wording and the page onto each criterion (the model's own retyped text and page guesses are not trusted)."""
from __future__ import annotations

from difflib import SequenceMatcher

from phase1 import llm, prompts
from phase1.reader import Document, Indication, Item, norm

SNAP_SIMILARITY = 0.80   # my choice (not from a policy file): model text this close to a PDF item is replaced by the item


def _walk(node):
    """Every criterion under a node. Skips anything that is not a node (the model sometimes puts text in `branches`)."""
    if not isinstance(node, dict):
        return
    if node.get("node_type") == "criterion":
        yield node
    for c in node.get("children") or []:
        yield from _walk(c)
    branches = node.get("branches")
    for b in (branches.values() if isinstance(branches, dict) else []):
        yield from _walk(b)


def find_item(items: list[Item], quote: str, description: str) -> tuple[Item | None, bool]:
    """The PDF item holding this criterion. (item, exact): exact is True when the quote sits verbatim inside the item."""
    q = norm(quote or "")
    if q:
        hits = [it for it in items if q in norm(it.text)]
        if hits:
            return hits[0], True
    d = norm(description or "")
    best = max(items, key=lambda it: SequenceMatcher(None, d, norm(it.text)).ratio(), default=None)
    if best and SequenceMatcher(None, d, norm(best.text)).ratio() >= 0.6:
        return best, False
    return None, False


def ground(raw: dict, ind: Indication) -> list[str]:
    """Fill page + exact PDF wording on every criterion; returns plain-language flags for what could not be grounded."""
    flags: list[str] = []
    seen: dict[str, int] = {}
    for cs in raw.get("criteria_sets", []):
        for c in _walk(cs.get("root") or {}):
            cid = c.get("criterion_id") or "criterion"
            seen[cid] = seen.get(cid, 0) + 1
            if seen[cid] > 1:
                c["criterion_id"] = f"{cid}_{seen[cid]}"
            quote = c.pop("source_quote", "")
            if not quote and (c.get("source") or {}).get("page"):
                continue  # an unchanged criterion from an earlier draft keeps its page and wording
            item, exact = find_item(ind.items, quote, c.get("description", ""))
            if item is None:
                c["source"] = {"page": None, "section": ind.name, "policy": None}
                flags.append(f"{ind.indication_id}.{c['criterion_id']}: not found in the PDF text (page left empty)")
                continue
            c["source"] = {"page": item.page, "section": ind.name, "policy": None}
            if SequenceMatcher(None, norm(c.get("description", "")), norm(item.text)).ratio() >= SNAP_SIMILARITY:
                c["description"] = item.text
    return flags


def extract(doc: Document, ind: Indication) -> tuple[dict, list[str]]:
    system = prompts.build_criteria_prompt(doc.template, ind.text, doc.sha256)
    user = f"Indication: {ind.name}\n\nSource text:\n{ind.text}"
    raw = llm.call_json(system, user, stage=f"extract_criteria[{ind.name}]")
    flags = ground(raw, ind)
    raw["indication_id"] = ind.indication_id
    return raw, flags
