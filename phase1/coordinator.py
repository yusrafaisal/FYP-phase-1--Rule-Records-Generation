"""PART 5 - COORDINATOR ("the agent on top"). Plain code, fixed order:
reader -> extractor (all indications in parallel) -> verifier -> code fixes -> fixer on remaining errors (max `rounds`) -> record.
`chat_fix` is the same fixer, but driven by staff feedback instead of the verifier."""
from __future__ import annotations

import re
import time
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date

from phase1 import extractor, fixer, llm, reader, reviewer, verifier

ENVELOPE_SYSTEM = """From the first page of an insurance drug-coverage policy, return ONLY this JSON object:
{"drug_name": "...", "generic_name": "...", "manufacturer": "..." or null, "route": "iv_infusion"|"subcutaneous"|"oral"|"other",
 "benefit_type": "medical"|"pharmacy", "hcpcs_codes": [codes that are literally printed, else []],
 "routing_notes": "1-3 sentences in your own words: how requests are routed (prior authorization, medical vs pharmacy or Part B vs
  Part D rules, where codes are listed). Do NOT include printed-copy disclaimers or dates.", "products_affected": "..." or null}
Never guess a value that the text does not support; use null."""


@dataclass
class Draft:
    record: dict
    doc: reader.Document
    findings: dict[str, list[verifier.Finding]] = field(default_factory=dict)   # indication_id -> remaining findings
    log: list[str] = field(default_factory=list)
    recent: dict[str, list[str]] = field(default_factory=dict)   # indication_id -> what the fixer last changed (shown to the reviewer)


def drug_terms(d: Draft) -> tuple:
    """Words that name the requested drug (brand and generic), e.g. ('orencia', 'abatacept')."""
    svc = d.record.get("service", {})
    words = [str(svc.get("drug_name") or "").split("(")[0].split(" ")[0], str(svc.get("generic_name") or "").split(" ")[0]]
    return tuple(w.lower() for w in words if len(w) > 3)


def rules_of(d: Draft) -> str:
    return d.record.get("review", {}).get("staff_rules", "") or ""


def _first(pattern: str, text: str) -> str | None:
    m = re.search(pattern, text, re.I)
    return m.group(1).strip() if m else None


def _date(s: str | None) -> str | None:
    if not s:
        return None
    for fmt in ("%B %d, %Y", "%m/%d/%Y", "%B %d %Y"):
        try:
            from datetime import datetime
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            pass
    return None


def _hcpcs(value) -> tuple[str, str]:
    """'J2356:Injection, tezepelumab-ekko, 1 mg' -> ('J2356', 'Injection, tezepelumab-ekko, 1 mg'): the code field holds the code only."""
    m = re.match(r"^\s*([A-Z]\d{4})\b[\s:,\-]*(.*)$", str(value))
    return (m.group(1), m.group(2).strip()) if m else (str(value).strip(), "")


def build_envelope(doc: reader.Document, drug: str) -> dict:
    text = doc.raw_text[:6000]  # first pages incl. the running header (dates, line of business)
    info = llm.call_json(ENVELOPE_SYSTEM, text, stage="envelope", max_tokens=4000, effort="low")
    full = doc.raw_text
    lob = (_first(r"Line of Business:\s*([A-Za-z ]+)", full) or "").lower().strip()
    if not lob:   # the profile lists text that identifies each line of business (e.g. Blue Shield: "Promise Health Plan" = medicaid)
        variants = (doc.template.get("line_of_business_variants") or {}).values()
        lob = next((v["line_of_business"] for v in variants if any(m in full for m in v.get("match", []))), "unknown")
    bt = info.get("benefit_type") if info.get("benefit_type") in ("medical", "pharmacy") else "pharmacy"
    rec_id = f"{reader.slugify(drug)}__{doc.payer_id}__{lob.replace(' ', '_')}"
    exclusions = []
    boiler = (doc.template.get("exclusion_section") or {}).get("boilerplate_prefix")
    if boiler and reader.norm(boiler)[:80] in reader.norm(full):
        exclusions.append({"indication_name": "Experimental/Investigational use (as printed under every indication's exclusions)",
                           "reason": "unproven", "source": {"page": next((p for p, t in doc.lines if reader.norm(boiler)[:40] in reader.norm(t)), None),
                                                          "section": "Exclusions NOTE", "policy": None}, "notes": boiler})
    exclusions += reader.not_covered_items(doc)   # the policy's own "conditions not covered" list (free, no model)
    return {
        "$schema": "rule_record_v2", "record_id": rec_id, "status": "draft",
        "policy_source": {"policy_number": _first(r"Policy (?:Number|No\.?)[:\s]+([A-Z0-9.\-]+)", full) or "UNKNOWN",
                          "effective_date": _date(_first(r"Effective Date[\s.:]*(\d{1,2}/\d{1,2}/\d{4}|[A-Z][a-z]+ \d{1,2}, \d{4})", full) or _first(r"Effective Date:\s*([A-Za-z0-9 ,/]+?)(?:\n|$)", full) or _first(r"Effective:\s*(\d{1,2}/\d{1,2}/\d{4})", full)),
                          "retrieved_date": date.today().isoformat(), "document_sha256": doc.sha256, "pdf_path": Path(doc.pdf_path).name,
                          "payer_name": doc.payer_id, "line_of_business": lob, "predecessor_policy_number": None, "related_policies": []},
        "service": {"drug_name": info.get("drug_name") or drug, "generic_name": info.get("generic_name") or "", "manufacturer": info.get("manufacturer"),
                    "route": info.get("route") or "other", "hcpcs_codes": [{"code": _hcpcs(c)[0], "description": _hcpcs(c)[1], "source": {"page": None, "section": None, "policy": None}} for c in info.get("hcpcs_codes") or []],
                    "admin_cpt_codes": [], "products_affected": info.get("products_affected")},
        "payer": {"payer_id": doc.payer_id, "payer_name": doc.payer_id},
        "benefit_routing": {"benefit_type": bt, "applies_to_this_request": True, "routing_notes": info.get("routing_notes") or "",
                            "site_of_care_policy_link": None, "medicare_advantage_precedence": None},
        "indications": [], "exclusions": exclusions,
        "review": {"reviewer": None, "review_date": None, "confidence": None, "golden_cases_added": 0,
                   "notes": ["Generated by phase1 (draft agent). routing_notes and drug fields are model-written: check them. NOT human-reviewed."],
                   "auto_flags": [], "indication_status": {}},
    }


def _process(doc: reader.Document, ind: reader.Indication, rounds: int, log: list[str]) -> tuple[dict, list[verifier.Finding]]:
    raw, flags = extractor.extract(doc, ind)
    log += [f"{ind.indication_id}: {f}" for f in flags]
    findings = verifier.check_indication(raw, ind, doc)
    for r in range(rounds + 1):
        n = verifier.apply_code_fixes(raw, findings)
        if n:
            log.append(f"{ind.indication_id}: code repaired {n} page/wording finding(s)")
        findings = verifier.check_indication(raw, ind, doc)
        errors = [f for f in findings if f.severity == "error"]
        if not errors or r == rounds:
            break
        try:
            prop = fixer.propose(doc, ind, raw, verifier.feedback_from(errors))
        except Exception as e:  # a broken fixer answer must never throw away the draft we already paid for
            log.append(f"{ind.indication_id}: fixer round {r + 1} failed ({type(e).__name__}: {str(e)[:150]}); draft kept")
            break
        if prop.ok:
            log.append(f"{ind.indication_id}: fixer round {r + 1} applied ({len(prop.diff)} change(s))")
            raw = prop.after
            before_sig = {(f.kind, f.criterion_id) for f in errors}
            findings = verifier.check_indication(raw, ind, doc)
            if {(f.kind, f.criterion_id) for f in findings if f.severity == "error"} == before_sig:
                log.append(f"{ind.indication_id}: no progress after round {r + 1}; stopping so no more money is spent on it")
                break
        else:
            log.append(f"{ind.indication_id}: fixer round {r + 1} rejected by guards: {prop.problems}")
            break
    return raw, findings


def draft(pdf_path: str, payer_id: str, drug: str, rounds: int = 1, workers: int = 8, ai_review: bool = False) -> Draft:
    doc = reader.read(pdf_path, payer_id)
    log = [f"reader: {len(doc.indications)} indication(s): {[i.name for i in doc.indications]}"] + [f"reader warning: {w}" for w in doc.warnings]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        env_f = pool.submit(build_envelope, doc, drug)
        futs = [(ind, pool.submit(_process, doc, ind, rounds, log)) for ind in doc.indications]
        record = env_f.result()
        results = []
        for ind, f in futs:
            try:
                results.append((ind, f.result()))
            except Exception as e:  # one failing indication must not lose the others
                log.append(f"{ind.indication_id}: FAILED ({type(e).__name__}: {str(e)[:200]}); kept as an EMPTY indication so it shows up as an error")
                shell = {"indication_name": ind.name, "coverage_status": "addressed", "icd10_codes": [], "prescriber_specialties_accepted": [],
                         "criteria_sets": [], "indication_id": ind.indication_id}
                results.append((ind, (shell, verifier.check_indication(shell, ind, doc))))   # -> an 'empty_indication' error the fixer can act on
    d = Draft(record, doc, log=log)
    for ind, (raw, findings) in results:
        record["indications"].append(raw)
        record["review"]["indication_status"][ind.indication_id] = "draft"
        d.findings[ind.indication_id] = findings
    if ai_review:
        d.log += ai_review_all(d, workers)
    refresh_flags(d)
    return d


def refresh_consistency(d: Draft) -> None:
    """The same PDF sentence (e.g. the combination-exclusion line) must carry the same parameter names in every indication."""
    groups: dict[str, list] = {}
    for ind in d.record["indications"]:
        for cs in ind.get("criteria_sets", []):
            for c in extractor._walk(cs.get("root") or {}):
                groups.setdefault(reader.norm(str(c.get("description"))), []).append((ind["indication_id"], c.get("criterion_id"), frozenset((c.get("parameters") or {}).keys())))
    found: dict[str, list] = {i: [] for i in d.findings}
    for entries in groups.values():
        if len({e[0] for e in entries}) < 2:
            continue
        counts: dict = {}
        for _, _, keys in entries:
            counts[keys] = counts.get(keys, 0) + 1
        top = max(counts.values())
        common = [k for k, v in counts.items() if v == top]
        if len(common) != 1:
            continue                        # no clear majority: do not guess
        for iid, cid, keys in entries:
            if keys != common[0] and iid in found:
                found[iid].append(verifier.Finding("inconsistent_parameters", "warning", iid, cid,
                                                   "the same PDF sentence is stored with different parameter names in the other indications",
                                                   "use the same parameter names as the others: " + ", ".join(sorted(common[0]))))
    for iid, fs in found.items():
        d.findings[iid] = [f for f in d.findings[iid] if f.kind != "inconsistent_parameters"] + fs


def refresh_flags(d: Draft) -> None:
    """The record's auto_flags must describe the CURRENT version, not the first draft."""
    refresh_consistency(d)
    d.record["review"]["auto_flags"] = [f.line() for fs in d.findings.values() for f in fs if f.severity != "info"]


def _each(d: Draft, ids: list[str], fn, workers: int = 8) -> dict:
    """Run fn(indication_id) for several indications at once; one failure never stops the others."""
    out = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {i: pool.submit(fn, i) for i in ids}
        for i, f in futs.items():
            try:
                out[i] = f.result()
            except Exception as e:
                out[i] = e
    return out


def _ids(d: Draft) -> list[str]:
    return [i["indication_id"] for i in d.record["indications"]]


def recheck_all(d: Draft) -> None:
    for i in _ids(d):
        recheck(d, i)


def ai_review_all(d: Draft, workers: int = 8) -> list[str]:
    """One reviewer call per indication, in parallel. Returns plain-language notes about calls that failed."""
    res = _each(d, _ids(d), lambda i: ai_review(d, i), workers)
    refresh_flags(d)
    return [f"{i}: AI review failed ({type(r).__name__}: {str(r)[:150]})" for i, r in res.items() if isinstance(r, Exception)]


def open_issues(d: Draft, indication_id: str, include_warnings: bool = True) -> list[verifier.Finding]:
    keep = ("error", "warning") if include_warnings else ("error",)
    return [f for f in d.findings.get(indication_id, []) if f.severity in keep]


def fix_open_all(d: Draft, include_warnings: bool = True, workers: int = 4) -> dict:
    """The fixer on every indication that has open issues: {indication_id: Proposal or the exception}."""
    ids = [i for i in _ids(d) if open_issues(d, i, include_warnings)]
    return _each(d, ids, lambda i: fix_open_errors(d, i, include_warnings), workers)


def chat_fix_many(d: Draft, ids: list[str], feedback: str, workers: int = 4) -> dict:
    return _each(d, ids, lambda i: chat_fix(d, i, feedback), workers)


def chat_fix(d: Draft, indication_id: str, feedback: str) -> fixer.Proposal:
    """Staff feedback -> proposal (nothing is changed until the caller accepts it).
    The fixer also gets the verifier's open findings, so a vague message like 'fix the issues' still has something concrete to act on."""
    ind = next(i for i in d.doc.indications if i.indication_id == indication_id)
    current = next(i for i in d.record["indications"] if i["indication_id"] == indication_id)
    open_findings = [f for f in d.findings.get(indication_id, []) if f.severity in ("error", "warning")]
    if open_findings:
        feedback += ("\n\nOpen findings from the automatic checks on this indication (use them when the staff message asks you to fix issues; "
                     "do not change anything else):\n" + verifier.feedback_from(open_findings))
    return fixer.propose(d.doc, ind, current, feedback, rules_of(d))


def fix_open_errors(d: Draft, indication_id: str, include_warnings: bool = False) -> fixer.Proposal:
    issues = open_issues(d, indication_id, include_warnings)
    return chat_fix(d, indication_id, "Fix the open issues listed below.\n" + verifier.feedback_from(issues))


def accept(d: Draft, indication_id: str, proposal: fixer.Proposal) -> list[verifier.Finding]:
    """Apply a proposal. The free checks run again at once; the model reviewer's old findings are dropped because they
    described the previous version (call `ai_review` again to get a fresh opinion)."""
    ind = next(i for i in d.doc.indications if i.indication_id == indication_id)
    idx = next(n for n, i in enumerate(d.record["indications"]) if i["indication_id"] == indication_id)
    d.record["indications"][idx] = proposal.after
    d.recent[indication_id] = proposal.diff[:10]
    d.record["review"]["indication_status"][indication_id] = "in_review"
    d.findings[indication_id] = verifier.check_indication(proposal.after, ind, d.doc, drug_terms(d))
    for _ in range(3):      # free repairs (page, exact PDF wording, a wrong flag) the fixer may have missed; one repair can expose the next
        if not verifier.apply_code_fixes(proposal.after, d.findings[indication_id]):
            break
        d.findings[indication_id] = verifier.check_indication(proposal.after, ind, d.doc, drug_terms(d))
    refresh_flags(d)
    return d.findings[indication_id]


def recheck(d: Draft, indication_id: str) -> list[verifier.Finding]:
    """Re-run the free checks on the current version of one indication (after a hand edit, or just to look again).
    Model-reviewer findings stay: they describe this same version."""
    ind = next(i for i in d.doc.indications if i.indication_id == indication_id)
    raw = next(i for i in d.record["indications"] if i["indication_id"] == indication_id)
    kept = [f for f in d.findings.get(indication_id, []) if f.kind.startswith("llm_")]
    d.findings[indication_id] = verifier.check_indication(raw, ind, d.doc, drug_terms(d)) + kept
    refresh_flags(d)
    return d.findings[indication_id]


def ai_review(d: Draft, indication_id: str) -> list[verifier.Finding]:
    """Model call: the reviewer agent reads the PDF text and the current version and adds its findings to the report."""
    ind = next(i for i in d.doc.indications if i.indication_id == indication_id)
    raw = next(i for i in d.record["indications"] if i["indication_id"] == indication_id)
    code = [f for f in d.findings.get(indication_id, []) if not f.kind.startswith("llm_")]
    d.findings[indication_id] = code + reviewer.review(ind, raw, rules_of(d), "\n".join(d.recent.get(indication_id, [])))
    refresh_flags(d)
    return d.findings[indication_id]


def _sig(d: Draft, i: str) -> frozenset:
    return frozenset((f.kind, f.criterion_id) for f in open_issues(d, i))


def _counts(d: Draft, i: str) -> tuple[int, int]:
    fs = d.findings.get(i, [])
    return sum(f.severity == "error" for f in fs), sum(f.severity == "warning" for f in fs)


def apply_many(d: Draft, results: dict, label: str, ai: bool = True, save=None) -> tuple[list[str], list[str], list[str]]:
    """Apply every usable fixer result at once (valid, with a real change), run the free checks and (if ai) the reviewer on what changed,
    and save ONE new version through `save(note)`. Returns (plain-language lines, applied ids, ids that could not be fixed this time)."""
    lines, applied, stuck = [], [], []
    before = {}
    for i, pr in results.items():
        if isinstance(pr, Exception):
            lines.append(f"{i}: the fixer failed ({type(pr).__name__}: {str(pr)[:150]})"); stuck.append(i)
        elif not pr.ok:
            lines.append(f"{i}: change NOT applied, blocked by a guard: " + "; ".join(pr.problems)); stuck.append(i)
        elif not pr.diff:
            lines.append(f"{i}: the fixer proposed no change" + (f" ({pr.note[:120]})" if pr.note else "")); stuck.append(i)
        else:
            before[i] = (_counts(d, i), _sig(d, i))
            accept(d, i, pr)
            applied.append(i)
            lines.append(f"{i}: applied {len(pr.diff)} change(s):\n    " + "\n    ".join(x[:110] for x in pr.diff[:6]))
    if applied:
        if ai:
            for i, r in _each(d, applied, lambda i: ai_review(d, i)).items():
                if isinstance(r, Exception):
                    lines.append(f"{i}: AI review failed ({type(r).__name__}: {str(r)[:120]})")
        refresh_flags(d)
        for i in applied:
            (e0, w0), sig0 = before[i]
            e1, w1 = _counts(d, i)
            lines.append(f"{i}: errors {e0} -> {e1}, warnings {w0} -> {w1}")
            if _sig(d, i) == sig0:
                stuck.append(i)
        if save:
            save(f"{label}: " + ", ".join(applied))
    return lines, applied, stuck


def auto_fix(d: Draft, rounds: int = 3, ai: bool = True, save=None, workers: int = 8, include_warnings: bool = False, progress=None) -> list[str]:
    """Fix -> apply -> new version -> review, repeated until nothing is open, no progress, or `rounds` is used up.
    `rounds` is my choice (not from a policy file): it caps the money one click can spend.
    By default only ERRORS are chased; warnings are the reviewer's softer opinions and are fixed only when asked.
    `progress(text)` is called after every step so the page can show it live."""
    out, stuck = [], set()
    def emit(line):
        out.append(line)
        if progress:
            progress(line)
    for r in range(1, rounds + 1):
        todo = [i for i in _ids(d) if i not in stuck and open_issues(d, i, include_warnings)]
        if not todo:
            break
        t0 = time.monotonic()
        emit(f"--- round {r}: fixing {', '.join(todo)}")
        res = _each(d, todo, lambda i: fix_open_errors(d, i, include_warnings), workers)
        if any(isinstance(x, llm.SpendCapExceeded) for x in res.values()):
            emit("stopped: the spending cap was reached"); break
        lines, applied, st = apply_many(d, res, f"auto-fix round {r}", ai, save)
        for ln in lines:
            emit(ln)
        stuck |= set(st)
        emit(f"(round {r} took {time.monotonic() - t0:.0f} s)")
        if not applied:
            break
    left = [i for i in _ids(d) if open_issues(d, i, include_warnings)]
    emit("done: nothing open" if not left else "done: still open in " + ", ".join(f"{i} ({_counts(d, i)[0]} errors, {_counts(d, i)[1]} warnings)" for i in left)
         + ". These need a decision from you: add a rule in 'Your rules' or tell the fixer exactly what to change.")
    return out


def compare(old: dict, new: dict) -> list[str]:
    """Plain-language list of what changed between two versions of a record (free, no model). Used by the page's 'Compare versions'."""
    out = []
    old_by = {i["indication_id"]: i for i in old.get("indications", [])}
    for ind in new.get("indications", []):
        iid = ind["indication_id"]
        if iid not in old_by:
            out.append(f"{iid}: new indication")
            continue
        lines = fixer.diff(old_by[iid], ind)
        out += [f"{iid}: {x}" for x in lines]
    out += [f"{iid}: indication is gone" for iid in old_by if iid not in {i["indication_id"] for i in new.get("indications", [])}]
    if old.get("exclusions") != new.get("exclusions"):
        out.append(f"exclusions: {len(old.get('exclusions', []))} -> {len(new.get('exclusions', []))} item(s)")
    if old.get("review", {}).get("staff_rules", "") != new.get("review", {}).get("staff_rules", ""):
        out.append("your rules: changed")
    olds, news = old.get("review", {}).get("indication_status", {}), new.get("review", {}).get("indication_status", {})
    out += [f"{i}: status {olds.get(i)} -> {news.get(i)}" for i in news if olds.get(i) != news.get(i)]
    return out

