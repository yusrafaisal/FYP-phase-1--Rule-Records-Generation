"""PART 1 - READER: PDF -> pages -> relevant region -> indications, each with numbered text items and page numbers.
Plain code. The model is used once, to list the indication names (llm.call_json). Payer quirks come from payer_profiles/."""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import fitz  # PyMuPDF

from phase1 import llm
from phase1.prompts import DISCOVER_SYSTEM

ROOT = Path(__file__).resolve().parent.parent
Line = tuple[int, str]  # (page number starting at 1, text)


@dataclass
class Item:
    """One requirement-sized piece of PDF text (a bullet, a numbered line, a sentence group)."""
    page: int
    text: str


@dataclass
class Indication:
    indication_id: str
    name: str
    lines: list[Line]
    items: list[Item]

    @property
    def text(self) -> str:
        return "\n".join(t for _, t in self.lines)


@dataclass
class Document:
    pdf_path: str
    sha256: str
    payer_id: str
    template: dict
    lines: list[Line]
    region: list[Line]
    raw_text: str = ""     # every line incl. running headers (dates, line of business live there)
    indications: list[Indication] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", re.sub(r"\(.*?\)", "", name).lower()).strip("_")


def load_profile(payer_id: str) -> dict:
    return json.loads((ROOT / "payer_profiles" / f"{payer_id}.json").read_text(encoding="utf-8"))


def read_lines(pdf_path: str, strip_repeated: bool = True) -> list[Line]:
    """All lines with their page. Odd spaces fixed; lines repeated on most pages (running headers/footers) removed."""
    with fitz.open(pdf_path) as pdf:
        pages = [p.get_text().replace(" ", " ") for p in pdf]
    per_page = [[ln.strip() for ln in t.split("\n") if ln.strip()] for t in pages]
    repeated = set()
    if strip_repeated and len(pages) >= 3:
        counts = Counter(norm(ln) for lines in per_page for ln in set(lines))
        repeated = {k for k, c in counts.items() if c >= 0.6 * len(pages) and k}
    out: list[Line] = []
    for n, lines in enumerate(per_page, 1):
        out += [(n, ln) for ln in lines if norm(ln) not in repeated and not re.match(r"^Page:? \d+ of \d+$", ln)]
    return out


def pick_template(profile: dict, text: str, warnings: list[str]) -> dict:
    hits = [t for t in profile["templates"] if any(n in text for n in t["detect"].get("must_contain_any", []))]
    if len(hits) != 1:
        warnings.append(f"template detection matched {len(hits)} templates; using {(hits or profile['templates'])[0]['template_id']}")
    return (hits or profile["templates"])[0]


def _heading_key(s: str) -> str:
    return norm(re.sub(r"^\d+\.\s*", "", s).rstrip(":"))


def select_region(lines: list[Line], template: dict) -> list[Line]:
    """Keep the criteria part of the policy; drop background, references, disclaimers (headings come from the profile)."""
    span = template.get("criteria_span")
    if span:  # Humana: from the first indication-name line to the last "Back to top"
        start_m, end_m = span["block_start_marker"], span["block_end_marker"]
        first = next((i for i, (_, t) in enumerate(lines) if start_m in t), None)
        last = max((i for i, (_, t) in enumerate(lines) if end_m in t), default=None)
        if first is not None and last is not None and last > first:
            return lines[max(first - 1, 0): last + 1]
    sm = template.get("section_map", {})
    keep = {_heading_key(h) for hs in sm.get("keep", {}).values() for h in hs}
    skip = {_heading_key(h) for h in sm.get("skip", [])}
    out, on = [], True
    for ln in lines:
        k = _heading_key(ln[1])
        if k in skip:
            on = False
        elif k in keep:
            on = True
        if on:
            out.append(ln)
    return out


_MARK = re.compile(r"^(?:[•●◦▪*\-–—]\s*|\(?[A-Za-z0-9]{1,4}[.)](?:\s+|$)|(?:Criteria|Exclusion)\s*#\d+)")   # "2." alone on a line is a marker too
_LEAD = re.compile(r"^(?:(?:Criteria|Exclusion)\s*#\d+\s*|[•●◦▪\-–—]\s*|\(?[A-Za-z0-9]{1,4}[.)](?:\s+|$))")
_ABBREV_END = re.compile(r"\b(?:e\.g|i\.e|etc|vs)\.$", re.I)   # a line ending like this is not the end of a sentence


def _join(parts: list[str]) -> str:
    """Join wrapped lines with a space, but not after a line-end hyphen ('allele-' + 'mismatched' -> 'allele-mismatched')."""
    out = parts[0]
    for x in parts[1:]:
        out += x if out.endswith(("\u2010", "-")) else " " + x
    return out


def drop_boilerplate_note(lines: list[Line], template: dict) -> list[Line]:
    """Remove the payer's fixed exclusions NOTE (profile: exclusion_section.boilerplate_prefix) from an indication's text.
    The coordinator records it once at record level, so the model must not turn it into a criterion."""
    boiler = norm((template.get("exclusion_section") or {}).get("boilerplate_prefix") or "")[:40]
    if not boiler:
        return lines
    out, skipping = [], False
    for p, t in lines:
        if not skipping and boiler and norm(t).startswith(boiler):
            skipping = True
        if not skipping:
            out.append((p, t))
        elif t.rstrip().endswith("."):
            skipping = False
    return out


def _is_label(t: str, labels: frozenset) -> bool:
    """A section label, not requirement text: 'Reauthorization', 'Covered Doses:', 'ICD-10:'. Labels = the profile's phase words,
    or any short line (4 words or fewer) that ends with a colon."""
    t = t.strip()
    return bool(t) and (norm(t.rstrip(":")) in labels or (t.endswith(":") and len(t.split()) <= 4))


def split_items(lines: list[Line], labels: frozenset = frozenset()) -> list[Item]:
    """Group lines into requirement-sized items: a new item starts at a bullet/number marker, after a sentence end, and around labels."""
    items: list[Item] = []
    cur: list[str] = []
    page = 1

    def flush():
        nonlocal cur
        if cur:
            items.append(Item(page, _join(cur)))
            cur = []

    for p, t in lines:
        lab = _is_label(t, labels)
        if cur and (lab or _MARK.match(t) or (cur[-1].rstrip().endswith((".", "?", ":", "!")) and not _ABBREV_END.search(cur[-1].rstrip()))):
            flush()
        if not cur:
            page = p
        cur.append(t)
        if lab:
            flush()
    flush()
    for it in items:
        it.text = _LEAD.sub("", it.text, count=1).strip()
    return [it for it in items if it.text]


def discover(region: list[Line]) -> list[dict]:
    text = "\n".join(t for _, t in region)
    out = llm.call_json(DISCOVER_SYSTEM, text, stage="discover_indications", max_tokens=8192, effort="low")
    return out.get("indications", [])


def _list_lines(region: list[Line], template: dict) -> set[int]:
    """Line numbers of the policy's up-front list of conditions (profile: conditions_list start/end markers).
    Those bullets name every indication but hold no criteria, so a heading must never be matched there."""
    cl = template.get("conditions_list") or {}
    a, b = cl.get("start_marker"), cl.get("end_marker")
    if not (a and b):
        return set()
    i = next((n for n, (_, t) in enumerate(region) if a in t), None)
    if i is None:
        return set()
    j = next((n for n in range(i, len(region)) if b in region[n][1]), None)
    return set(range(i, (j if j is not None else i) + 1))


def not_covered_items(doc: Document) -> list[dict]:
    """The policy's own list of conditions that are NOT covered (profile: exclusion_section.heading_pattern) -> one record-level
    exclusion per item, as in samples_rr/xolair__cigna__commercial.json. Two layouts: numbered items (Cigna 'CONDITIONS NOT COVERED')
    and a plain list under a sentence (UHC '<Drug> is unproven and not medically necessary for the treatment of:').
    Pure code: nothing is paraphrased, the PDF's own text is copied. Humana has no such list: its exclusions are real criteria."""
    pat = (doc.template.get("exclusion_section") or {}).get("heading_pattern")
    if not pat:
        return []
    try:
        head = re.compile(rf"\s*(?:{pat.replace('<Drug>', '.+?')})\s*:?\s*", re.I)
    except re.error:
        return []
    sm = doc.template.get("section_map", {})
    stop = {_heading_key(h) for h in sm.get("skip", [])}
    for name, hs in sm.get("keep", {}).items():
        if name != "exclusions":
            stop |= {_heading_key(h) for h in hs}
    start = next((i for i, (_, t) in enumerate(doc.lines) if head.fullmatch(t)), None)
    if start is None:
        return []
    heading_text = doc.lines[start][1].strip().rstrip(":")
    body: list[Line] = []
    for p, t in doc.lines[start + 1:]:
        if _heading_key(t) in stop:
            break
        if t.strip() and not re.match(r"^\s*Page \d+ of \d+", t):
            body.append((p, t))
    section = heading_text.title() if heading_text.isupper() else heading_text
    numbered = any(re.match(r"^\d+\.\s+\S", t) for _, t in body)
    items: list[tuple[int, list[str]]] = []
    for p, t in body:
        if not numbered:
            t = _LEAD.sub("", t, count=1).strip()
        starts_item = bool(re.match(r"^\d+\.\s+\S", t)) if numbered else not (items and t[:1].islower())   # plain list: a lowercase line continues the previous item
        if starts_item:
            items.append((p, [t]))
        elif items:
            items[-1][1].append(t)
    out = []
    for page, parts in items:
        if numbered:
            text = _LEAD.sub("", _join(parts), count=1).strip()
            title, _, rest = text.partition(". ")
        else:
            title, rest = _join(parts).strip(), heading_text
        out.append({"indication_name": title.strip().rstrip("."), "reason": "unproven",
                    "source": {"page": page, "section": section, "policy": None}, "notes": rest.strip()[:400]})
    return out


def read(pdf_path: str, payer_id: str) -> Document:
    warnings: list[str] = []
    lines = read_lines(pdf_path)
    profile = load_profile(payer_id)
    template = pick_template(profile, "\n".join(t for _, t in lines), warnings)
    region = select_region(lines, template)
    raw_text = "\n".join(t for _, t in read_lines(pdf_path, strip_repeated=False))
    doc = Document(pdf_path, hashlib.sha256(Path(pdf_path).read_bytes()).hexdigest(), payer_id, template, lines, region,
                   raw_text=raw_text, warnings=warnings)
    found = discover(region)
    skip = _list_lines(region, template)  # the 'Condition(s) listed in policy' bullets repeat every indication name
    starts, pos = [], 0
    for d in found:
        q = norm(d.get("heading_quote") or d["indication_name"])
        i = next((i for i in range(pos, len(region)) if i not in skip and q and q in norm(region[i][1])), None)
        if i is None:
            warnings.append(f"could not find the heading of '{d['indication_name']}' in the PDF text; skipped")
            continue
        starts.append((i, d["indication_name"]))
        pos = i + 1
    used: set[str] = set()
    kw = (template.get("phase_detection") or {}).get("keywords") or {}
    labels = frozenset(norm(w) for ws in kw.values() for w in (ws if isinstance(ws, list) else [ws]))
    keep = template.get("section_map", {}).get("keep", {})
    tail = {_heading_key(h) for name, hs in keep.items() if any(w in name for w in ("history", "revision")) for h in hs}
    for n, (i, name) in enumerate(starts):
        end = starts[n + 1][0] if n + 1 < len(starts) else len(region)
        cut = next((j for j in range(i + 1, end) if _heading_key(region[j][1]) in tail), end)   # the policy's own history table is not criteria
        sl = drop_boilerplate_note(region[i:cut], template)
        iid, k = slugify(name), 2
        while iid in used:
            iid, k = f"{slugify(name)}_{k}", k + 1
        used.add(iid)
        doc.indications.append(Indication(iid, name, sl, split_items(sl, labels)))
    return doc
