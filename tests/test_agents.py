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
    assert len(calls) == 2 and any("no progress" in line for line in d.log)


def test_recheck_reruns_the_verifier():
    d = coordinator.draft(PDF, "humana", "Orencia")
    assert coordinator.recheck(d, "psoriatic_arthritis") is d.findings["psoriatic_arthritis"]


def test_vague_chat_message_still_carries_the_open_findings_to_the_fixer():
    seen = {}
    def spy(system, user, stage):
        if stage.startswith("fix"):
            seen["user"] = user
            return fixed_psa(), 10, 10
        return fake(system, user, stage)
    llm.set_backend(spy)
    d = coordinator.draft(PDF, "humana", "Orencia", rounds=0)       # rounds=0: leave the errors in place
    assert any(f.kind == "waiver_scope" for f in d.findings["psoriatic_arthritis"])
    coordinator.chat_fix(d, "psoriatic_arthritis", "fix issues")
    assert "waiver_scope" in seen["user"] and "fix issues" in seen["user"]
    coordinator.fix_open_errors(d, "psoriatic_arthritis")
    assert "Fix the open issues" in seen["user"]


def _review_backend(findings):
    def b(system, user, stage):
        if stage.startswith("review"):
            return {"findings": findings}, 3000, 300
        return fake(system, user, stage)
    return b


def test_ai_review_adds_findings_checks_quotes_and_survives_recheck():
    llm.set_backend(_review_backend([
        {"criterion_id": "psa.age_requirement_18_plus", "category": "wrong_parameter", "severity": "error", "problem": "age differs",
         "evidence_quote": "at least 18 years of age or older", "suggestion": "use 18"},
        {"criterion_id": "no.such.id", "category": "invented", "severity": "error", "problem": "made up", "evidence_quote": "words that are not in the pdf", "suggestion": "remove"}]))
    d = coordinator.draft(PDF, "humana", "Orencia")
    iid = "psoriatic_arthritis"
    fs = coordinator.ai_review(d, iid)
    llm_f = [f for f in fs if f.kind.startswith("llm_")]
    assert len(llm_f) == 2
    good = next(f for f in llm_f if f.kind == "llm_wrong_parameter")
    assert good.severity == "error" and good.criterion_id == "psa.age_requirement_18_plus"
    bad = next(f for f in llm_f if f.kind == "llm_invented")
    assert bad.severity == "warning" and bad.criterion_id is None and "not found in the PDF" in bad.message   # unverifiable -> only a warning
    assert len([f for f in coordinator.recheck(d, iid) if f.kind.startswith("llm_")]) == 2                   # free re-check keeps them
    prop = coordinator.chat_fix(d, iid, "fix issues")
    coordinator.accept(d, iid, prop)
    assert not [f for f in d.findings[iid] if f.kind.startswith("llm_")]                                    # new version -> old opinion dropped


def test_reviewer_ignores_garbage_answers():
    llm.set_backend(_review_backend("not a list"))
    d = coordinator.draft(PDF, "humana", "Orencia")
    assert coordinator.ai_review(d, "psoriatic_arthritis") is not None


def test_draft_with_ai_review_fixes_all_at_once_and_keeps_flags_current():
    llm.set_backend(_review_backend([{"criterion_id": None, "category": "missing_requirement", "severity": "error", "problem": "x",
                                      "evidence_quote": "at least 18 years of age or older", "suggestion": "add"}]))
    d = coordinator.draft(PDF, "humana", "Orencia", ai_review=True)
    assert any(f.kind == "llm_missing_requirement" for f in d.findings["psoriatic_arthritis"])
    assert any("llm_missing_requirement" in x for x in d.record["review"]["auto_flags"])          # flags describe the current findings
    res = coordinator.fix_open_all(d)
    assert set(res) == {"psoriatic_arthritis"} and res["psoriatic_arthritis"].after
    coordinator.accept(d, "psoriatic_arthritis", res["psoriatic_arthritis"])
    assert not any("llm_" in x for x in d.record["review"]["auto_flags"])                           # the old opinion is gone from the saved flags too


def test_fragment_of_a_pdf_sentence_is_not_called_a_paraphrase_and_duplicate_sets_are_flagged():
    doc = reader.read(PDF, "humana")
    ind = doc.indications[0]
    raw = copy.deepcopy(fixed_psa())
    ids = {c["criterion_id"]: c for c in fixer._criteria(raw).values()}
    ids["psa.part_d.usti"]["description"] = "Preferred ustekinumab product (i.e., Stelara, Otulfi, Yesintek)"
    assert not [f for f in verifier.check_indication(raw, ind, doc) if f.criterion_id == "psa.part_d.usti" and f.kind in ("paraphrased", "no_source_match")]
    raw["criteria_sets"].append(copy.deepcopy(raw["criteria_sets"][0]))
    assert any(f.kind == "duplicate_criteria_set" for f in verifier.check_indication(raw, ind, doc))
    assert any("CRITERIA SETS: 1 -> 2" in line for line in fixer.diff(fixed_psa(), raw))


def test_auto_fix_applies_saves_a_version_per_round_and_stops():
    calls = {"review": 0}
    def backend(system, user, stage):
        if stage.startswith("review"):
            calls["review"] += 1
            f = [{"criterion_id": None, "category": "missing_requirement", "severity": "error", "problem": "x",
                  "evidence_quote": "at least 18 years of age or older", "suggestion": "add"}] if calls["review"] == 1 else []
            return {"findings": f}, 3000, 300
        return fake(system, user, stage)
    llm.set_backend(backend)
    d = coordinator.draft(PDF, "humana", "Orencia", rounds=0)
    saved = []
    lines = coordinator.auto_fix(d, rounds=3, ai=True, save=saved.append)
    assert saved and all("auto-fix round" in n for n in saved)       # a new version per round that changed something
    assert lines[-1].startswith("done")
    assert sum(x.startswith("--- round") for x in lines) <= 3        # the loop stops by itself


def test_guards_block_a_second_criteria_set_and_duplicate_criteria():
    before = fixed_psa()
    dup = copy.deepcopy(before)
    dup["criteria_sets"].append(copy.deepcopy(dup["criteria_sets"][0]))
    assert any("number of criteria sets" in p for p in fixer.check_fix(before, dup))
    dup2 = copy.deepcopy(before)
    first = dup2["criteria_sets"][0]["root"]["children"][0]
    again = copy.deepcopy(first)
    again["criterion_id"] = first["criterion_id"] + "_2"      # the model's usual way of duplicating: same text, new id
    dup2["criteria_sets"][0]["root"]["children"].append(again)
    assert any("duplicate" in p for p in fixer.check_fix(before, dup2))


def test_same_sentence_in_part_b_and_part_d_is_not_a_duplicate():
    before = fixed_psa()
    after = copy.deepcopy(before)
    sel = next(c for c in after["criteria_sets"][0]["root"]["children"] if c.get("node_type") == "select_by")
    sel["branches"]["part_b"]["children"].append(copy.deepcopy(sel["branches"]["part_d"]["children"][0]))     # the Part D sentence also under Part B
    assert not any("duplicate" in p for p in fixer.check_fix(before, after))


def test_rules_reach_fixer_and_reviewer_and_representation_findings_are_only_warnings():
    seen = []
    def backend(system, user, stage):
        seen.append((stage.split("[")[0], user))
        if stage.startswith("review"):
            return {"findings": [{"criterion_id": None, "category": "list_type", "severity": "error", "problem": "stored as examples",
                                  "evidence_quote": "at least 18 years of age or older", "suggestion": "x"}]}, 3000, 300
        return fake(system, user, stage)
    llm.set_backend(backend)
    d = coordinator.draft(PDF, "humana", "Orencia", rounds=0)
    d.record["review"]["staff_rules"] = "A product group is ONE list item."
    fs = coordinator.ai_review(d, "psoriatic_arthritis")
    assert next(f for f in fs if f.kind == "llm_list_type").severity == "warning"        # a storage opinion is never an error
    coordinator.chat_fix(d, "psoriatic_arthritis", "fix")
    assert all("A product group is ONE list item." in u for st, u in seen if st in ("review", "fix"))


def test_auto_fix_reports_progress_and_ignores_warnings_unless_asked():
    llm.set_backend(fake)
    d = coordinator.draft(PDF, "humana", "Orencia", rounds=0)
    d.findings["psoriatic_arthritis"] = [verifier.Finding("paraphrased", "warning", "psoriatic_arthritis", None, "w")]
    steps = []
    lines = coordinator.auto_fix(d, rounds=2, ai=False, progress=steps.append)
    assert steps == lines and lines[-1].startswith("done: nothing open")                   # warnings alone start no model call


def test_accept_also_applies_the_free_code_repairs():
    doc = reader.read(PDF, "humana")
    d = coordinator.draft(PDF, "humana", "Orencia", rounds=0)
    iid = "psoriatic_arthritis"
    after = copy.deepcopy(fixed_psa())
    for c in fixer._criteria(after).values():
        c.pop("source_quote", None)
        c["source"] = {"page": 1, "section": "x", "policy": None}          # wrong page on purpose: the PDF text is on page 2
    prop = fixer.Proposal(d.record["indications"][0], after, ["x"], True)
    coordinator.accept(d, iid, prop)
    assert not [f for f in d.findings[iid] if f.kind in ("page_mismatch", "page_missing")]


def test_requested_drug_inside_its_own_regimen_and_inconsistent_parameter_names_are_flagged():
    d = coordinator.draft(PDF, "humana", "Orencia", rounds=0)
    d.record["service"].update({"drug_name": "Orencia (abatacept) Intravenous", "generic_name": "abatacept"})
    raw = d.record["indications"][0]
    ind = d.doc.indications[0]
    c = next(x for x in fixer._criteria(raw).values() if x["criterion_id"] == "psa.step_therapy_infliximab_or_simponi_aria")
    c["parameters"]["required_regimens"] = [["Orencia", "calcineurin inhibitor"]]
    kinds = {f.kind for f in verifier.check_indication(raw, ind, d.doc, coordinator.drug_terms(d))}
    assert "drug_in_own_regimen" in kinds
    # two indications, same sentence, different parameter names -> the odd one is flagged
    sentence = "Combination therapy with other biologics (e.g. Cosentyx, Enbrel)."
    def ind_with(iid, params):
        return {"indication_id": iid, "criteria_sets": [{"root": {"node_type": "group", "operator": "ALL", "children": [
            {"node_type": "criterion", "criterion_id": iid + ".x", "criterion_type": "combination_exclusion", "description": sentence, "parameters": params}]}}]}
    d.record["indications"] = [ind_with("a", {"excluded_drugs": [], "excluded_classes_are_examples": True}),
                               ind_with("b", {"excluded_drugs": [], "excluded_classes_are_examples": True}),
                               ind_with("c", {"examples": [], "excluded_classes_are_examples": True})]
    d.findings = {"a": [], "b": [], "c": []}
    coordinator.refresh_flags(d)
    assert [f.kind for f in d.findings["c"]] == ["inconsistent_parameters"] and not d.findings["a"] and not d.findings["b"]


def _fast_backend(answer, seen=None):
    def b(system, user, stage):
        if stage.startswith("fix"):
            if seen is not None:
                seen.append("small" if "DRAFT CRITERIA" in user else "full")
            return (answer if "DRAFT CRITERIA" in user else fixed_psa()), 500, 300
        return fake(system, user, stage)
    return b


def test_fast_fix_changes_only_the_named_criterion_and_needs_no_full_rewrite():
    seen = []
    llm.set_backend(_fast_backend({"changes": [{"criterion_id": "psa.age_requirement_18_plus", "parameters": {"age_years_min": 18, "note": "x"}}],
                                   "remove": [], "needs_structure_change": False, "fixer_note": "ok"}, seen))
    d = coordinator.draft(PDF, "humana", "Orencia", rounds=0)
    prop = coordinator.chat_fix(d, "psoriatic_arthritis", "add a note to the age criterion")
    assert seen == ["small"] and prop.ok and any("PARAMS  psa.age_requirement_18_plus" in x for x in prop.diff)
    assert len(prop.diff) == 1                                   # nothing else changed


def test_fast_fix_falls_back_to_the_full_rewrite_when_it_cannot_help():
    for answer in ({"changes": [], "remove": [], "needs_structure_change": True},                       # needs a new criterion
                   {"changes": [{"criterion_id": "no.such.id", "parameters": {}}], "remove": []},      # unknown id
                   {"unexpected": 1}):                                                                  # malformed
        seen = []
        llm.set_backend(_fast_backend(answer, seen))
        d = coordinator.draft(PDF, "humana", "Orencia", rounds=0)
        coordinator.chat_fix(d, "psoriatic_arthritis", "fix")
        assert seen == ["small", "full"], answer


def test_fast_fix_with_nothing_to_change_is_an_honest_no_change_not_a_second_call():
    seen = []
    llm.set_backend(_fast_backend({"changes": [], "remove": [], "needs_structure_change": False, "fixer_note": "already right"}, seen))
    d = coordinator.draft(PDF, "humana", "Orencia", rounds=0)
    prop = coordinator.chat_fix(d, "psoriatic_arthritis", "fix")
    assert seen == ["small"] and not prop.diff and prop.note == "already right"


def test_same_sentence_in_the_initial_and_the_reauthorization_set_is_not_a_duplicate():
    before = fixed_psa()
    second = copy.deepcopy(before["criteria_sets"][0])
    second["therapy_phase"] = "continuation"
    before["criteria_sets"][0]["therapy_phase"] = "initial"
    before["criteria_sets"].append(second)               # two sets that legitimately repeat the same PDF sentences
    after = copy.deepcopy(before)
    assert not any("duplicate" in p for p in fixer.check_fix(before, after))
    first = after["criteria_sets"][0]["root"]["children"][0]
    again = copy.deepcopy(first); again["criterion_id"] += "_2"
    after["criteria_sets"][0]["root"]["children"].append(again)    # a real duplicate inside ONE set is still blocked
    assert any("duplicate" in p for p in fixer.check_fix(before, after))


def _plain_doc(pdf, payer):
    lines = reader.read_lines(str(ROOT / "drug-payer_policies" / pdf))
    template = reader.pick_template(reader.load_profile(payer), "\n".join(t for _, t in lines), [])
    return reader.Document(pdf, "", payer, template, lines, lines)


def test_not_covered_lists_numbered_cigna_and_plain_uhc_and_nothing_for_payers_without_one():
    cigna = reader.not_covered_items(_plain_doc("Cigna/xolair_cigna.pdf", "cigna"))
    assert [e["indication_name"][:20] for e in cigna] == ["Atopic Dermatitis", "Concurrent use of an", "Eosinophilic Gastroe", "Latex Allergy in Hea"]
    assert all(e["reason"] == "unproven" and e["source"]["page"] and e["source"]["section"] == "Conditions Not Covered" for e in cigna)
    uhc = reader.not_covered_items(_plain_doc("UHC/orencia_uhc.pdf", "uhc"))
    assert [e["indication_name"] for e in uhc] == ["Multiple sclerosis", "Systemic lupus erythematosus", "Uveitis associated with Behçet’s disease"]
    assert reader.not_covered_items(_plain_doc("UHC/cimzia_uhc.pdf", "uhc")) == []                       # this UHC policy has no such list
    assert reader.not_covered_items(_plain_doc("Humana/orencia_humana.pdf", "humana")) == []             # Humana's exclusions are criteria, not a list


def test_an_indication_whose_extraction_crashes_stays_in_the_record_as_an_empty_error():
    def backend(system, user, stage):
        if stage.startswith("extract"):
            raise RuntimeError("model unavailable")
        return fake(system, user, stage)
    llm.set_backend(backend)
    d = coordinator.draft(PDF, "humana", "Orencia", rounds=0)
    ind = next(i for i in d.record["indications"] if i["indication_id"] == "psoriatic_arthritis")
    assert ind["criteria_sets"] == []
    assert any(f.kind == "empty_indication" and f.severity == "error" for f in d.findings["psoriatic_arthritis"])
    assert any("empty_indication" in x for x in d.record["review"]["auto_flags"])
    assert any("FAILED" in line for line in d.log)


def test_a_fix_may_add_a_missing_phase_but_not_remove_a_set_or_add_a_second_one_for_the_same_phase():
    initial = {"tier": "medically_necessary", "therapy_phase": "initial", "root": copy.deepcopy(DRAFT["criteria_sets"][0]["root"])}
    renewal = {"tier": "medically_necessary", "therapy_phase": "continuation", "root": copy.deepcopy(DRAFT["criteria_sets"][0]["root"])}
    one = {"indication_name": "X", "criteria_sets": [initial]}
    both = {"indication_name": "X", "criteria_sets": [initial, renewal]}
    twice_initial = {"indication_name": "X", "criteria_sets": [initial, copy.deepcopy(initial)]}
    def sets_problem(b, a):
        return [p for p in fixer.check_fix(b, a) if "number of criteria sets" in p]
    assert not sets_problem(one, both)                 # the missing Reauthorization set may be added
    assert sets_problem(both, one)                     # a set may not be removed
    assert sets_problem(one, twice_initial)            # a second 'initial' set is not a missing phase
    assert sets_problem(both, {"indication_name": "X", "criteria_sets": [initial, renewal, copy.deepcopy(renewal)]})


def test_split_items_keeps_list_numbers_labels_and_abbreviations_out_of_the_wrong_item():
    lines = [(1, "1."), (1, "Age is consistent with the FDA approved indication (12 years of age and older)"), (1, "2."),
             (1, "Not used with other immunomodulators (e.g."), (1, "Nucala, Xolair, Dupixent)"), (1, "3."), (1, "Dose does not exceed the maximum"),
             (1, "Reauthorization"), (1, "3."), (1, "Patient is responding to therapy"), (1, "Covered Doses:"), (1, "210 mg once every 4 weeks")]
    texts = [i.text for i in reader.split_items(lines, frozenset({"reauthorization"}))]
    assert texts == ["Age is consistent with the FDA approved indication (12 years of age and older)",
                     "Not used with other immunomodulators (e.g. Nucala, Xolair, Dupixent)", "Dose does not exceed the maximum",
                     "Reauthorization", "Patient is responding to therapy", "Covered Doses:", "210 mg once every 4 weeks"]


def test_tezspire_blue_shield_items_are_clean_and_the_history_table_is_not_part_of_the_last_indication():
    def backend(system, user, stage):
        return {"indications": [{"indication_name": n, "heading_quote": n} for n in ("Severe Asthma", "Chronic Rhinosinusitis with Nasal Polyposis (CRSwNP)")]}, 100, 50
    llm.set_backend(backend)
    doc = reader.read(str(ROOT / "drug-payer_policies" / "Blue-Shield" / "tezspire_blueshield.pdf"), "blue_shield")
    items = [i.text for ind in doc.indications for i in ind.items]
    assert len(doc.indications) == 2 and not any(t.rstrip().endswith((" 2.", " 3.", " 4.", " b.", " c.")) for t in items)
    assert not any(t.rstrip(". ").endswith(("Reauthorization", "Covered Doses", "Coverage Period")) and len(t.split()) > 3 for t in items)
    assert any(t.endswith("(e.g. Nucala, Xolair, Dupixent)") for t in items)
    assert not any("Date of Last Annual Review" in t for t in items)


def test_envelope_takes_line_of_business_effective_date_and_hcpcs_code_from_the_pdf_and_profile():
    path = ROOT / "drug-payer_policies" / "Blue-Shield" / "tezspire_blueshield.pdf"
    doc = _plain_doc("Blue-Shield/tezspire_blueshield.pdf", "blue_shield")
    doc.raw_text = "\n".join(t for _, t in reader.read_lines(str(path), strip_repeated=False))
    llm.set_backend(lambda system, user, stage: ({"drug_name": "Tezspire", "generic_name": "tezepelumab-ekko", "route": "subcutaneous", "benefit_type": "medical",
                                                  "hcpcs_codes": ["J2356:Injection, tezepelumab-ekko, 1 mg"], "routing_notes": "x"}, 100, 50))
    rec = coordinator.build_envelope(doc, "Tezspire")
    assert rec["policy_source"]["line_of_business"] == "commercial" and rec["record_id"].endswith("__blue_shield__commercial")
    assert rec["policy_source"]["effective_date"] == "2026-03-01"
    assert rec["service"]["hcpcs_codes"][0]["code"] == "J2356" and rec["service"]["hcpcs_codes"][0]["description"].startswith("Injection")


def test_one_required_agent_is_not_an_ambiguous_list():
    doc = reader.read(PDF, "humana")
    ind = doc.indications[0]
    raw = {"indication_id": ind.indication_id, "indication_name": ind.name, "criteria_sets": [{"therapy_phase": "initial", "root": {
        "node_type": "group", "operator": "ALL", "children": [crit("x.one", "Inadequate response to an intranasal glucocorticoid", "intranasal", params={"required_agents": ["intranasal glucocorticoid"]}),
                                                               crit("x.two", "Trial of two drugs", "two", params={"required_agents": ["a", "b"]})]}}]}
    flagged = {f.criterion_id for f in verifier.check_indication(raw, ind, doc) if f.kind == "ambiguous_list"}
    assert flagged == {"x.two"}


def test_compare_lists_what_changed_between_two_versions_of_a_record():
    old = {"indications": [{"indication_id": "a", "indication_name": "A", "criteria_sets": [{"therapy_phase": "initial", "root": {"node_type": "group", "operator": "ALL", "children": [
        crit("a.one", "First sentence here", "q", params={"x": 1})]}}]}], "exclusions": [], "review": {"staff_rules": "", "indication_status": {"a": "draft"}}}
    new = copy.deepcopy(old)
    new["indications"][0]["criteria_sets"][0]["root"]["children"][0]["parameters"] = {"x": 2}
    new["indications"].append({"indication_id": "b", "indication_name": "B", "criteria_sets": []})
    new["exclusions"] = [{"indication_name": "Asthma"}]
    new["review"]["staff_rules"] = "a rule"
    new["review"]["indication_status"]["a"] = "verified"
    lines = coordinator.compare(old, new)
    assert "a: PARAMS  a.one: parameters changed" in lines and "b: new indication" in lines
    assert "exclusions: 0 -> 1 item(s)" in lines and "your rules: changed" in lines and "a: status draft -> verified" in lines
    assert coordinator.compare(new, new) == []


def test_the_page_shows_the_compare_section_once_there_are_two_versions(tmp_path, monkeypatch):
    from streamlit.testing.v1 import AppTest
    monkeypatch.setattr(store, "RUNS", tmp_path)
    llm.set_backend(fake)
    d = coordinator.draft(PDF, "humana", "Orencia", rounds=0)
    store.save(d.record, "first draft from the PDF")
    d.record["review"]["staff_rules"] = "a rule"
    store.save(d.record, "rules for the fixer changed")
    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=30)
    at.session_state["draft"] = d
    at.run()
    assert not at.exception
    assert any("Compare versions" in h.value for h in at.sidebar.header)
    assert any("your rules: changed" in c.value for c in at.sidebar.code)
