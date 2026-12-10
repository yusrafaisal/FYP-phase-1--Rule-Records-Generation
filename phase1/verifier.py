"""PART 3 - VERIFIER: maps a drafted indication back onto the PDF text and reports what is missing, changed or odd.
Plain code, free to run. A Finding with `fix` set can be repaired by code alone (a page number, the exact PDF wording)."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from difflib import SequenceMatcher

from phase1.extractor import _walk
from phase1 import reader
from phase1.reader import Document, Indication, norm

# Cut-offs below are MY choices (not from a policy file); change them here if reports are too noisy or too quiet.
SAME_WORDING = 0.97      # at or above: the description is the PDF's text
FIX_WORDING = 0.70       # between this and SAME_WORDING (and similar length): small changes -> code restores the PDF wording
PARAPHRASE = 0.60        # between this and FIX_WORDING: a paraphrase (warning); below: not found in the PDF (error)
WAIVER_COVERAGE = 0.5   # share of the waiver sentence's words a criterion must contain to count as that waiver
FRAGMENT = 0.90         # a description that is one unbroken piece of the PDF text, covering at least this share of itself, counts as PDF wording
MIN_ITEM_WORDS = 8       # shorter PDF lines (headings, labels) are not treated as requirements
NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
                "twelve": 12}
_BOILERPLATE = re.compile(r"^(does the member|note:|approval duration|back to top|plan year)|uncontrolled|printed", re.I)
_INVENTED_BOUNDARY = re.compile(r"(\.99\d*|\.001|\.999|^9999$)")


@dataclass
class Finding:
    kind: str
    severity: str                 # error | warning | info
    indication_id: str
    criterion_id: str | None
    message: str
    suggestion: str = ""
    fix: dict | None = None       # {"set_page": 2} or {"set_description": "..."}: code can repair it without the model

    def line(self) -> str:
        where = f"{self.indication_id}.{self.criterion_id}" if self.criterion_id else self.indication_id
        return f"[{self.severity.upper():7}] {self.kind:<18} {where}: {self.message}" + (f"  -> {self.suggestion}" if self.suggestion else "")


def _ratio(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


def _numbers(value, key=""):
    if isinstance(value, bool):
        return
    if isinstance(value, (int, float)):
        yield key, value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _numbers(v, k)
    elif isinstance(value, list):
        for v in value:
            yield from _numbers(v, key)


def _has_select_by(node: dict) -> bool:
    if node.get("node_type") == "select_by":
        return True
    return any(_has_select_by(c) for c in node.get("children") or [])


def _select_nodes(node):
    if not isinstance(node, dict):
        return
    if node.get("node_type") == "select_by":
        yield node
    for c in node.get("children") or []:
        yield from _select_nodes(c)
    for b in (node.get("branches") or {}).values():
        yield from _select_nodes(b)


def check_indication(raw: dict, ind: Indication, doc: Document, drug_terms: tuple = ()) -> list[Finding]:
    iid, out = ind.indication_id, []
    ind_norm = " " + norm(ind.text) + " "
    pdf_text = "\n".join(t for _, t in doc.lines)
    pdf_numbers = set(re.findall(r"\d+(?:\.\d+)?", pdf_text))
    pdf_words = set(norm(pdf_text).split())
    crits = [c for cs in raw.get("criteria_sets", []) for c in _walk(cs.get("root") or {})]
    if not crits and ind.items:
        out.append(Finding("empty_indication", "error", iid, None, "this indication has no criteria at all, although its PDF section has text",
                           "draft it again, or ask the fixer to extract it"))
    elif crits and all(c.get("criterion_type") == "diagnosis" for c in crits) and len(ind.items) > 2:   # "> 2" is my choice
        out.append(Finding("only_diagnosis", "warning", iid, None, "the only criterion is the diagnosis, but the PDF section has more text",
                           "check that the real requirements were extracted"))

    for c in crits:
        cid, desc = c.get("criterion_id"), c.get("description", "")
        dn = norm(desc)
        best = max(ind.items, key=lambda it: _ratio(dn, norm(it.text)), default=None)
        r = _ratio(dn, norm(best.text)) if best else 0.0
        page = (c.get("source") or {}).get("page")
        # 1. page
        if page is None:
            out.append(Finding("page_missing", "error", iid, cid, "no page, so this criterion cannot be traced to the PDF",
                               f"page {best.page}" if best and r >= 0.5 else "", {"set_page": best.page} if best and r >= 0.5 else None))
        elif best and r >= 0.85 and best.page != page:
            out.append(Finding("page_mismatch", "warning", iid, cid, f"page says {page} but the text is on page {best.page}",
                               f"page {best.page}", {"set_page": best.page}))
        boiler = norm((doc.template.get("exclusion_section") or {}).get("boilerplate_prefix") or "")
        if boiler and "experimental investigational" in dn and "experimental investigational" in boiler:
            out.append(Finding("record_level_note", "warning", iid, cid, "this is the payer's fixed Experimental/Investigational NOTE; it is stored once in the record-level exclusions",
                               "remove it from the criteria tree", {"remove": True}))
            continue
        # 2. wording
        m = SequenceMatcher(None, dn, ind_norm, autojunk=False).find_longest_match(0, len(dn), 0, len(ind_norm)) if dn else None
        is_fragment = bool(m) and m.size >= FRAGMENT * len(dn)   # one PDF sentence split into two criteria
        if dn and dn not in ind_norm and not is_fragment:
            if r >= FIX_WORDING and best and 0.6 <= len(dn) / max(len(norm(best.text)), 1) <= 1.6:
                out.append(Finding("wording_changed", "warning", iid, cid, "wording differs slightly from the PDF",
                                   "use the PDF wording", {"set_description": best.text}))
            elif r >= PARAPHRASE:
                out.append(Finding("paraphrased", "warning", iid, cid, f"description is a paraphrase, not PDF text (similarity {r:.2f})",
                                   f"PDF says: {best.text[:160]}"))
            else:
                out.append(Finding("no_source_match", "error", iid, cid, f"no PDF text matches this description (best {r:.2f}); invented or merged",
                                   f"closest PDF text: {best.text[:160]}" if best else ""))
        if best and re.search(r"\bi\.e\b", best.text.lower()) and re.search(r"\be\.g\b", desc.lower()) and not re.search(r"\be\.g\b", best.text.lower()):
            out.append(Finding("ie_became_eg", "error", iid, cid, "the PDF says 'i.e.' (closed list) but the description says 'e.g.' (open list)",
                               "restore 'i.e.' and mark the list exhaustive"))
        if c.get("criterion_type") == "other" and desc.startswith("*"):
            out.append(Finding("footnote_as_criterion", "warning", iid, cid, "a footnote was made into its own criterion",
                               "attach it to the criterion it qualifies as a parameter (e.g. applies_to_benefit)"))
        # 3. numbers that are not in the PDF
        for key, val in _numbers(c.get("parameters", {})):
            s = str(int(val)) if float(val) == int(val) else str(val)
            if float(val) <= 2 or s in pdf_numbers:
                continue
            if any(w in pdf_words and v == val for w, v in NUMBER_WORDS.items()):
                continue
            kind = "invented_boundary" if _INVENTED_BOUNDARY.search(s) else "number_not_in_pdf"
            out.append(Finding(kind, "error" if kind == "invented_boundary" else "warning", iid, cid,
                               f"parameter {key}={s} does not appear in the PDF", "use the number the PDF states, or an operator key"))
        # 4. "i.e." means a closed list
        params = c.get("parameters", {}) or {}
        if ((re.search(r"\bi\.e\b", desc.lower()) or (best and re.search(r"\bi\.e\b", best.text.lower()) and r >= PARAPHRASE)) and "examples" in params
                and not any("exhaustive" in k for k in params)):
            out.append(Finding("closed_list", "error", iid, cid, "the PDF says 'i.e.' (a closed list) but the criterion treats the list as examples",
                               "keep the list as required agents and mark it exhaustive (agent_list_is_exhaustive: true)"))

    # 5. waiver scope (from the payer profile)
    detail = doc.template.get("special_logic_detail", {}).get("part_b_d_branch", {})
    for name, sentence in (detail.get("branch_exceptions") or {}).items():
        key = " ".join(norm(sentence).split()[:8])
        has_branch = any(_has_select_by(cs.get("root") or {}) for cs in raw.get("criteria_sets", []))
        sw = {w for w in norm(sentence.split(". ")[0]).split() if len(w) > 3}   # only the quoted policy sentence, not the profile's instructions after it
        waiver_as_criterion = any(len(sw & set(norm(c.get("description", "") + " " + str(c.get("parameters", ""))).split())) / max(len(sw), 1) >= WAIVER_COVERAGE
                                  for c in crits)
        if key and key in ind_norm and not (has_branch and waiver_as_criterion):
            out.append(Finding("waiver_scope", "error", iid, None,
                               f"the PDF has the sentence '{sentence[:110]}...' but the tree has no Part B / Part D branch (select_by), or the sentence is only in a notes field and not a criterion in the Part B branch",
                               "wrap ALL step-therapy criteria of that requirement in a select_by node: Part B branch = (requirements OR the continuation waiver), Part D branch = the requirements"))

    # 5b. an agent the PDF restricts to medical (Part B) benefits must not be in the Part D branch
    for agent in re.findall(r"prior therapy with ([A-Za-z ]+?) applies to medical benefits only", ind.text, re.I):
        for cs in raw.get("criteria_sets", []):
            for node in _select_nodes(cs.get("root") or {}):
                for bname, b in (node.get("branches") or {}).items():
                    if bname.lower().endswith("d") and any(agent.lower() in json.dumps(c.get("parameters", {})).lower() for c in _walk(b)):
                        out.append(Finding("wrong_branch", "error", iid, None, f"{agent} is for medical benefits only, but it is listed in the '{bname}' (pharmacy) branch",
                                           f"remove {agent} from the {bname} branch"))
    for c in crits:
        params = c.get("parameters", {}) or {}
        if c.get("criterion_type") == "step_therapy" and len(params.get("required_agents") or []) > 1 and not any(k in params for k in ("required_agents_any_of", "required_regimens", "agents_any_of")):
            out.append(Finding("ambiguous_list", "warning", iid, c.get("criterion_id"), "parameter 'required_agents' does not say whether ONE or ALL agents are needed",
                               "use required_agents_any_of for 'one of the following', required_regimens for combinations"))
        if params.get("same_indication_scope") is True and "same" not in ind_norm.split():
            out.append(Finding("scope_not_in_pdf", "warning", iid, c.get("criterion_id"), "same_indication_scope=true but the PDF text never says 'same'",
                               "set to false (the PDF states no scope)", {"set_param": {"same_indication_scope": False}}))
    # 5b2. the requested drug itself listed as something the member must have used or take along with it
    for c in crits:
        params = c.get("parameters", {}) or {}
        names = []
        for key in ("required_agents_any_of", "required_agents", "required_regimens", "agents_any_of"):
            for x in params.get(key) or []:
                names += [str(y) for y in x] if isinstance(x, list) else [str(x)]
        hit = next((n for n in names if any(re.search(rf"\b{re.escape(t)}\b", n.lower()) for t in drug_terms if t)), None)
        if hit and c.get("criterion_type") in ("step_therapy", "required_concomitant_therapy"):
            out.append(Finding("drug_in_own_regimen", "warning", iid, c.get("criterion_id"), f"the requested drug itself ('{hit}') is listed among the required agents/regimen",
                               "remove it: list only the other drugs the PDF requires"))
    # 5c. the same criteria written twice as two criteria sets (e.g. a made-up 'renewal' copy)
    sets = [tuple(sorted(norm(c.get("description", "")) for c in _walk(cs.get("root") or {}))) for cs in raw.get("criteria_sets", [])]
    if len(sets) > len(set(sets)):
        out.append(Finding("duplicate_criteria_set", "warning", iid, None, "two criteria sets contain exactly the same criteria",
                           "keep one set unless the PDF really has different initial and renewal criteria"))
    # 6. completeness: long PDF items that no criterion covers
    boiler = norm((doc.template.get("exclusion_section") or {}).get("boilerplate_prefix") or "")
    crit_words = [set(norm(c.get("description", "") + " " + str(c.get("parameters", ""))).split()) for c in crits]
    not_covered = [norm(e["indication_name"])[:40] for e in reader.not_covered_items(doc)]   # already recorded as record-level exclusions
    for it in ind.items:
        words = set(norm(it.text).split())
        if len(words) < MIN_ITEM_WORDS or _BOILERPLATE.search(it.text) or "does the member meet" in it.text.lower() or (boiler and norm(it.text)[:60] in boiler):
            continue
        if re.match(r"\s*Page \d+ of \d+", it.text):   # the running page header line, not policy text
            continue
        if "meets medical necessity if all the following" in it.text.lower() and len(words) < 20:   # a section heading ("<Indication> Meets medical necessity ..."); 20 is my choice
            continue
        if not_covered and (any(t and t in norm(it.text) for t in not_covered) or "not medically necessary for any other use" in norm(it.text)):
            continue
        cover = max((len(words & cw) / len(words) for cw in crit_words), default=0.0)
        if cover < 0.5:
            out.append(Finding("possibly_missing", "warning" if cover < 0.25 else "info", iid, None,
                               f"PDF text not clearly covered by any criterion (overlap {cover:.2f}): {it.text[:140]}",
                               "check whether a criterion is missing"))
    return out


def _remove(node, target) -> None:
    if not isinstance(node, dict):
        return
    if isinstance(node.get("children"), list):
        node["children"] = [c for c in node["children"] if c is not target]
        for c in node["children"]:
            _remove(c, target)
    for b in (node.get("branches") or {}).values() if isinstance(node.get("branches"), dict) else []:
        _remove(b, target)


def apply_code_fixes(raw: dict, findings: list[Finding]) -> int:
    """Repairs every finding that carries a `fix` (page numbers, exact PDF wording). Returns how many were applied."""
    by_id = {c.get("criterion_id"): c for cs in raw.get("criteria_sets", []) for c in _walk(cs.get("root") or {})}
    n = 0
    for f in findings:
        c = by_id.get(f.criterion_id)
        if not c or not f.fix:
            continue
        if f.fix.get("remove"):
            for cs in raw.get("criteria_sets", []):
                _remove(cs.get("root") or {}, c)
            n += 1
            continue
        if "set_param" in f.fix:
            c.setdefault("parameters", {}).update(f.fix["set_param"])
        if "set_page" in f.fix:
            c.setdefault("source", {})["page"] = f.fix["set_page"]
        if "set_description" in f.fix:
            c["description"] = f.fix["set_description"]
        n += 1
    return n


def feedback_from(findings: list[Finding]) -> str:
    return "\n".join(f"- {f.kind} ({f.criterion_id or 'whole indication'}): {f.message[:350]}. {f.suggestion[:300]}".strip() for f in findings)
