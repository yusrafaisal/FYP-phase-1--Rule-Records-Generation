"""Verifier, fixer, coordinator and store with fake model answers (no API cost). The PsA draft is a REAL model output."""
import copy
import json
from pathlib import Path

from phase1 import coordinator, fixer, llm, reader, store, verifier

ROOT = Path(__file__).resolve().parent.parent
PDF = str(ROOT / "drug-payer_policies" / "Humana" / "orencia_humana.pdf")
DRAFT = json.loads((ROOT / "tests" / "fixtures" / "psa_draft_real_model_output.json").read_text(encoding="utf-8"))
WAIVER = "For Medicare Part B requests, the step therapy requirements do not apply if the request is continuation of prior therapy within the past 365 days."


def crit(cid, desc, quote, ctype="step_therapy", params=None):
    return {"node_type": "criterion", "criterion_id": cid, "criterion_type": ctype, "description": desc, "criticality": "critical",
            "parameters": params or {}, "source_quote": quote}


def fixed_psa():
    d = copy.deepcopy(DRAFT)
    kids = d["criteria_sets"][0]["root"]["children"]
    infl, usti = kids[2], kids[3]
    d["criteria_sets"][0]["root"]["children"] = [kids[0], kids[1], {
        "node_type": "select_by", "selector_key": "benefit_part", "branches": {
            "part_b": {"node_type": "group", "operator": "ANY", "label": "Part B", "children": [
                {"node_type": "group", "operator": "ALL", "label": "step therapy", "children": [infl, usti]},
                crit("psa.part_b.waiver", WAIVER, "step therapy requirements do not apply", "other")]},
            "part_d": {"node_type": "group", "operator": "ALL", "label": "Part D", "children": [
                crit("psa.part_d.infl", "The member has had prior therapy, contraindication, or intolerance with: Remicade, Inflectra, Infliximab", "Remicade, Inflectra, Infliximab"),
                crit("psa.part_d.usti", "Preferred ustekinumab product (i.e., Stelara, Otulfi, Yesintek).", "Preferred ustekinumab product")]}}}, kids[4]]
    return d


def fake(system, user, stage):
    if stage.startswith("discover"):
        return {"indications": [{"indication_name": "Psoriatic Arthritis (PSA)", "heading_quote": "Psoriatic Arthritis (PSA)"}]}, 100, 50
    if stage == "envelope":
        return {"drug_name": "Orencia", "generic_name": "abatacept", "manufacturer": "Bristol Myers Squibb", "route": "iv_infusion",
                "benefit_type": "pharmacy", "hcpcs_codes": [], "routing_notes": "Prior authorization policy.", "products_affected": None}, 100, 50
    if stage.startswith("extract"):
        return copy.deepcopy(DRAFT), 5000, 3900
    if stage.startswith("fix"):
        return fixed_psa(), 6000, 4000
    raise AssertionError(stage)


def setup_function(_):
    llm.reset()
    llm.set_backend(fake)


def teardown_function(_):
    llm.set_backend(None)


def test_verifier_catches_missing_waiver_branch_in_the_real_draft():
    doc = reader.read(PDF, "humana")
    ind = doc.indications[0]
    kinds = {f.kind for f in verifier.check_indication(copy.deepcopy(DRAFT), ind, doc)}
    assert "waiver_scope" in kinds and "paraphrased" in kinds


def test_verifier_is_quiet_about_waiver_once_branches_exist():
    doc = reader.read(PDF, "humana")
    kinds = {f.kind for f in verifier.check_indication(fixed_psa(), doc.indications[0], doc)}
    assert "waiver_scope" not in kinds


def test_code_fix_restores_pdf_wording_and_page():
    doc = reader.read(PDF, "humana")
    ind = doc.indications[0]
    raw = copy.deepcopy(DRAFT)
    c = raw["criteria_sets"][0]["root"]["children"][1]
    c["description"], c["source"]["page"] = "The member is at least eighteen years of age or older", None
    fs = verifier.check_indication(raw, ind, doc)
    assert verifier.apply_code_fixes(raw, fs) >= 1
    assert c["description"] == "The member is at least 18 years of age or older" and c["source"]["page"] == 2


def test_fixer_guards_reject_a_rewrite_that_wipes_the_tree():
    doc = reader.read(PDF, "humana")
    wiped = copy.deepcopy(DRAFT)
    wiped["criteria_sets"][0]["root"]["children"] = [crit("x", "Something else entirely about a different drug", "member has a diagnosis")]
    assert any("survive" in p for p in fixer.check_fix(DRAFT, wiped))


def test_full_draft_runs_fix_loop_and_saves_versions(tmp_path):
    d = coordinator.draft(PDF, "humana", "Orencia")
    ra = d.record["indications"][0]
    assert any("fixer round 1 applied" in line for line in d.log)
    assert not [f for f in d.findings[ra["indication_id"]] if f.kind == "waiver_scope"]
    assert d.record["record_id"] == "orencia__humana__medicare" and d.record["policy_source"]["effective_date"] == "2026-01-01"
    assert d.record["exclusions"] and d.record["review"]["indication_status"] == {"psoriatic_arthritis": "draft"}
    p1 = store.save(d.record, "first draft", tmp_path)
    p2 = store.save(d.record, "second", tmp_path)
    assert [p.name for p in store.versions(d.record["record_id"], tmp_path)] == ["v001.json", "v002.json"]
    assert store.load(p2)["review"]["history"][-1]["version"] == 2


def test_chat_fix_proposes_and_accept_updates_status():
    d = coordinator.draft(PDF, "humana", "Orencia")
    prop = coordinator.chat_fix(d, "psoriatic_arthritis", "keep the lists closed: these are the only allowed drugs")
    assert prop.ok is True
    coordinator.accept(d, "psoriatic_arthritis", prop)
    assert d.record["review"]["indication_status"]["psoriatic_arthritis"] == "in_review"


def test_a_malformed_fixer_answer_is_rejected_and_the_draft_is_kept():
    """Real failure seen on the first live run: the model put text where a branch node belongs."""
    def bad_fix(system, user, stage):
        if stage.startswith("fix"):
            d = fixed_psa()
            d["criteria_sets"][0]["root"]["children"][2]["branches"]["notes"] = "Part B waiver applies"
            return d, 10, 10
        return fake(system, user, stage)
    llm.set_backend(bad_fix)
    d = coordinator.draft(PDF, "humana", "Orencia")
    assert len(d.record["indications"]) == 1
    assert any("rejected by guards" in line or "failed" in line for line in d.log)


REAL_V001 = json.loads((ROOT / "tests" / "fixtures" / "orencia_humana_draft_v001_real.json").read_text(encoding="utf-8"))


def test_verifier_flags_what_was_wrong_in_the_first_real_draft():
    """Real model output (draft v001): RA waiver only in a notes field, Simponi Aria in the Part D branch, E/I note as a criterion."""
    llm.set_backend(lambda s, u, st: ({"indications": [{"indication_name": i["indication_name"], "heading_quote": i["indication_name"]} for i in REAL_V001["indications"]]}, 1, 1))
    doc = reader.read(PDF, "humana")
    got = {ind.indication_id: {f.kind for f in verifier.check_indication(raw, ind, doc)} for ind, raw in zip(doc.indications, REAL_V001["indications"])}
    assert "waiver_scope" in got["rheumatoid_arthritis"] and "ambiguous_list" in got["rheumatoid_arthritis"]
    assert "wrong_branch" in got["psoriatic_arthritis"] and "closed_list" in got["psoriatic_arthritis"]
    assert "closed_list" in got["juvenile_idiopathic_arthritis"] and "wording_changed" in got["juvenile_idiopathic_arthritis"]
    assert "record_level_note" in got["prophylaxis_of_graft_vs_host_disease"]


def test_code_removes_the_note_criterion_and_restores_wording():
    llm.set_backend(lambda s, u, st: ({"indications": [{"indication_name": "Juvenile Idiopathic Arthritis", "heading_quote": "Juvenile Idiopathic Arthritis"}]}, 1, 1))
    doc = reader.read(PDF, "humana")
    raw = copy.deepcopy(REAL_V001["indications"][1])
    assert verifier.apply_code_fixes(raw, verifier.check_indication(raw, doc.indications[0], doc)) >= 2
    ids = [c["criterion_id"] for c in fixer._criteria(raw).values()]
    assert "jia.investigational_exclusion" not in ids
    assert fixer._criteria(raw)["jia.age_requirement"]["description"] == "The member must be 6 years of age or older."


def test_reader_joins_hyphen_wrapped_words_and_drops_the_note():
    llm.set_backend(lambda s, u, st: ({"indications": [{"indication_name": "Prophylaxis of Graft vs. Host Disease", "heading_quote": "Prophylaxis of Graft vs. Host Disease"}]}, 1, 1))
    ind = reader.read(PDF, "humana").indications[0]
    assert any("allele\u2010mismatched" in it.text for it in ind.items) and "Experimental" not in ind.text


def test_loop_stops_when_a_fix_makes_no_progress():
    calls = []
    def same_fix(system, user, stage):
        if stage.startswith("fix"):
            calls.append(stage)
            d = copy.deepcopy(DRAFT)              # "fixed" draft that still lacks the branch -> same error again
            d["criteria_sets"][0]["root"]["children"][0]["description"] = "The member has a diagnosis of active psoriatic arthritis"
            return d, 10, 10
        return fake(system, user, stage)
    llm.set_backend(same_fix)
    d = coordinator.draft(PDF, "humana", "Orencia", rounds=3)
    assert len(calls) == 1 and any("no progress" in line for line in d.log)


def test_recheck_reruns_the_verifier():
    d = coordinator.draft(PDF, "humana", "Orencia")
    assert coordinator.recheck(d, "psoriatic_arthritis") is d.findings["psoriatic_arthritis"]


AFTER_CHAT = json.loads((ROOT / "tests" / "fixtures" / "orencia_humana_after_chat_fixes.json").read_text(encoding="utf-8"))


def test_verifier_on_the_record_after_staff_fixes():
    """Real record after 12 versions. The two 'errors' the reviewer accepted were false alarms of the checker; the i.e./e.g. swap in JIA was real."""
    llm.set_backend(lambda s, u, st: ({"indications": [{"indication_name": i["indication_name"], "heading_quote": i["indication_name"]} for i in AFTER_CHAT["indications"]]}, 1, 1))
    doc = reader.read(PDF, "humana")
    got = {ind.indication_id: {f.kind for f in verifier.check_indication(raw, ind, doc)} for ind, raw in zip(doc.indications, AFTER_CHAT["indications"])}
    assert "waiver_scope" not in got["rheumatoid_arthritis"] and "wrong_branch" not in got["rheumatoid_arthritis"]
    assert "wrong_branch" not in got["psoriatic_arthritis"] and "footnote_as_criterion" in got["psoriatic_arthritis"]
    assert "ie_became_eg" in got["juvenile_idiopathic_arthritis"] and "closed_list" in got["juvenile_idiopathic_arthritis"]
    raw = copy.deepcopy(AFTER_CHAT["indications"][0])
    ind = doc.indications[0]
    verifier.apply_code_fixes(raw, verifier.check_indication(raw, ind, doc))
    assert all(c["parameters"].get("same_indication_scope") is not True for c in fixer._criteria(raw).values())
