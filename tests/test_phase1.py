"""Day-1 tests. No real model calls: llm.set_backend() feeds fake answers."""
import json
from pathlib import Path

import pytest

from phase1 import extractor, llm, reader, score

ROOT = Path(__file__).resolve().parent.parent
HUMANA = ROOT / "drug-payer_policies" / "Humana" / "orencia_humana.pdf"


@pytest.fixture(autouse=True)
def fresh_llm():
    llm.reset()
    yield
    llm.set_backend(None)


def fake_discover(system, user, stage):
    names = [("Rheumatoid Arthritis (RA)", "Rheumatoid Arthritis (RA)"), ("Juvenile Idiopathic Arthritis", "Juvenile Idiopathic Arthritis"),
             ("Psoriatic Arthritis (PSA)", "Psoriatic Arthritis (PSA)"), ("Prophylaxis of Graft vs. Host Disease", "Prophylaxis of Graft vs. Host Disease")]
    return {"indications": [{"indication_name": n, "heading_quote": q} for n, q in names]}, 100, 50


def test_reader_splits_humana_pdf_into_four_indications_with_pages():
    llm.set_backend(fake_discover)
    doc = reader.read(str(HUMANA), "humana")
    assert [i.indication_id for i in doc.indications] == ["rheumatoid_arthritis", "juvenile_idiopathic_arthritis",
                                                           "psoriatic_arthritis", "prophylaxis_of_graft_vs_host_disease"]
    assert doc.warnings == []
    ra, jia, psa, gvhd = doc.indications
    assert {it.page for it in ra.items} == {1} and {it.page for it in psa.items} == {2}
    assert "Background" not in gvhd.text and "Listed Indications" not in ra.text      # boilerplate stays out
    assert any(it.text.startswith("The member must be at least 18") for it in ra.items)   # "Criteria #2" label removed
    assert " " not in doc.indications[0].text


def test_extractor_copies_pdf_wording_and_page_onto_criteria():
    llm.set_backend(fake_discover)
    ra = reader.read(str(HUMANA), "humana").indications[0]
    raw = {"indication_name": ra.name, "criteria_sets": [{"root": {"node_type": "group", "operator": "ALL", "children": [
        {"node_type": "criterion", "criterion_id": "age", "criterion_type": "age_requirement", "criticality": "critical",
         "description": "Member must be at least 18 years of age or older", "source_quote": "at least 18 years of age", "parameters": {}},
        {"node_type": "criterion", "criterion_id": "age", "criterion_type": "other", "criticality": "critical",
         "description": "Something that is not in the PDF at all", "source_quote": "zebra giraffe", "parameters": {}}]}}]}
    llm.set_backend(lambda s, u, st: (raw, 10, 10))
    flags = extractor.ground(raw, ra)
    a, b = raw["criteria_sets"][0]["root"]["children"]
    assert a["description"] == "The member must be at least 18 years of age or older" and a["source"]["page"] == 1
    assert b["criterion_id"] == "age_2" and b["source"]["page"] is None and len(flags) == 1


def test_spending_cap_blocks_the_call(monkeypatch):
    monkeypatch.setenv("MAX_SPEND_USD", "0.0000001")
    llm.set_backend(lambda s, u, st: ({}, 1, 1))
    with pytest.raises(llm.SpendCapExceeded):
        llm.call_json("x" * 4000, "y" * 4000, stage="t")


def test_score_of_a_record_against_itself_is_perfect():
    rec = json.loads((ROOT / "samples_rr" / "orencia__humana__medicare.json").read_text(encoding="utf-8"))
    s = score.score(rec, rec)
    assert s["recall"] == 1.0 and s["page_agrees"] == s["gold_criteria"] and s["extra"] == 0
