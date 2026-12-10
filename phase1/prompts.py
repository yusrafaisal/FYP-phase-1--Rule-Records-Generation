"""Prompt texts and builders (copied from the old engine, which was tuned on real failures).
Only change: build_criteria_prompt takes the payer `template` dict directly."""
from __future__ import annotations

from phase1 import examples
from phase1.schema import CRITERION_TYPES

DISCOVER_SYSTEM = """You read insurance drug-coverage policy text and list every distinct \
disease/indication the policy actually sets coverage criteria for.

Rules:
- Only list indications that are ACTUALLY PRESENT in the given text. Never guess or add \
one because it is common for this drug elsewhere.
- Do not retype the criteria. For each indication, return a short verbatim quote (3-12 \
words, copied exactly, not paraphrased) of its heading or opening line, so the code can \
locate it in the source text.
- indication_id must be a short lowercase snake_case slug you make up from the indication \
name (e.g. "rheumatoid_arthritis", "atopic_dermatitis").

Return ONLY this JSON object, no prose: \
{"indications": [{"indication_id": "...", "indication_name": "...", "heading_quote": "..."}]}"""


CRITERIA_SYSTEM_TEMPLATE = """You read ONE indication's coverage-criteria text from an insurance \
drug policy and build its criteria tree exactly as structured below. Do not retype or \
summarize the source text as free narrative -- model its actual logical structure.

Tree node shapes (every node is one of these three, by "node_type"):
1. {{"node_type": "group", "operator": "ALL" | "ANY", "label": "...", "children": [node, ...]}}
2. {{"node_type": "criterion", "criterion_id": "short_snake_case", "criterion_type": "<one of: {criterion_types}>", \
"description": "...", "criticality": "critical" | "supporting", "parameters": {{...}}, "source_quote": "3-15 words copied \
EXACTLY from the given text, used to locate the real page -- never paraphrase this field"}}
{select_by_shape}

LOGIC RULES (follow exactly -- these decide whether the tree is satisfiable by a real patient):
- A numbered list under "Meets medical necessity if all the following are met" is an ALL group.
- A sub-list introduced by "ONE of the following", "any of the following" or "at least one of the following" \
(usually lettered a/b/c) is an ANY group with one child per option. NEVER put alternatives as separate \
children of an ALL group. "Meets ONE of the following" is the group label, never a criterion description.
- An option that reads "X AND both of the following: i. ... ii. ..." is a nested ALL group inside the ANY.
- Keep every alternative the text allows inside the criterion: "or contraindication to ...", "or has a medical \
reason why ... cannot be used", "or intolerable side effect". Do not shorten them away.
- Put drug names or classes the text lists as examples ("e.g., Avsola, Inflectra or Renflexis"; "anti-TNFs, \
interleukin inhibitors, JAK inhibitors, Otezla") in parameters.examples as a list of strings.
- "Covered Doses" applies to BOTH the initial and the continuation criteria set: put a dosing_per_fda_label \
criterion in each. When the dose depends on weight or age bands, use ONE dosing criterion with \
parameters.bands = [{{"weight_kg_min": .., "weight_kg_max": .., "dose": "..", "vials": ..}}] (or age_years_min/max), \
never one sibling criterion per band.
- A prefix such as "Effective 4/1 or after:" is not part of the requirement. Remove it from the description and \
set parameters.effective_from to that date text.
- criterion_type: use step_therapy for a required prior drug or drug-class trial, failure, intolerance or \
contraindication (including "preferred product" rules); prior_biologic_exposure only for history of biologic use; \
"other" only when nothing else fits.
- One criterion per distinct requirement. criterion_id must be unique inside its criteria set. Never emit a \
group or criteria_set with an empty children list.

Payer rules for THIS document (follow exactly, do not override with your own judgment):
- Tier values allowed: {tier_rule}
- Therapy-phase values allowed: {phase_rule}
- Duration convention: {duration_rule}
{special_logic_rule}

IMPORTANT -- completeness: emit one criteria_sets entry for EVERY (tier x phase) combination that \
actually appears in the text, not just the first one. If the text has both an initial/first-time \
block AND a separate continuation/renewal/reauthorization block, your criteria_sets array MUST have \
one entry for each -- never stop after the first block.

Return ONLY this JSON object, no prose:
{{"indication_name": "...", "coverage_status": "addressed", "icd10_codes": ["..."], \
"prescriber_specialties_accepted": ["..."], \
"criteria_sets": [{{"tier": ..., "therapy_phase": ..., "auth_duration_months": ..., \
"auth_duration_unit": "months"|"plan_year"|"dose_count"|"weeks"|null, "auth_duration_doses": ..., \
"root": <a node from above>}}, "... one more entry per additional tier/phase block found ..."]}}"""


PARAMETER_RULES = """PARAMETER AND FIELD RULES (use these exact key names so downstream code can read them):
- criticality: write "critical" for every requirement the text states. Use "supporting" ONLY when the sentence \
itself is hedged ("preferably", "consider", "if available"). Code re-checks this field.
- Minimum / maximum age: parameters.age_years_min / parameters.age_years_max (numbers).
- Drug names or classes the text gives as examples: parameters.examples (list of strings). Copy each name exactly \
as written, including a misspelling; do not correct it yourself.
- prescriber_specialty criteria: parameters.accepted_specialties (list of strings).
- Required trial length: parameters.required_duration_months (number).
- A required therapy "X in combination with Y or Z" is ONE step_therapy criterion: parameters.required_regimens = a \
list of acceptable regimens, each regimen a list of the drugs or classes that must be used TOGETHER, e.g. \
[["high-dose ICS", "LABA"], ["high-dose ICS", "LTRA"]]. Never list the parts of one regimen as separate alternatives.
- screening_or_lab criteria: parameters.lab_test (string), parameters.value_min / parameters.value_max (numbers), \
parameters.unit (string).
- dosing_per_fda_label criteria: parameters.max_dose_mg (number), or parameters.max_dose_mg_per_kg / \
parameters.max_dose_mg_per_m2 when the text gives a weight- or body-surface-based maximum; parameters.dose_min_mg only \
when the text states a minimum; parameters.frequency (string exactly as the text says, e.g. "every 2 or 4 weeks"), \
parameters.route (one word such as "subcutaneous" or "intravenous"). If the text allows several separate dose/frequency pairs, put them in parameters.options = a list of \
objects with those same keys. When the dose depends on weight, IgE or age tables the text only refers to, say so in \
parameters.dose_determination (a string).
- When one criterion offers alternatives the text joins with "or" (for example "chronic steroids OR two or more \
exacerbations"), keep every alternative in the description and list them in parameters.options (list of strings).
- Do not output empty values (empty lists, empty strings, null) inside parameters.
"""

WORKED_EXAMPLE = """

WORKED EXAMPLE (shows the format and logic only; the disease, drugs and numbers here are invented -- never copy \
them into your answer, and use the tier and phase values allowed for THIS document above):
Source text:
Example Disease
Initial: Meets medical necessity if all of the following are met:
1. Prescribed by or in consultation with a rheumatologist
2. Age 18 years or older
3. Inadequate response, intolerable side effect, or contraindication to methotrexate
4. ONE of the following:
   a. Used in combination with methotrexate
   b. Intolerance to methotrexate AND a trial of leflunomide
5. Not used in combination with another biologic (e.g., Drugone, Drugtwo)
6. Dose does not exceed 200 mg every 4 weeks
Reauthorization: Patient is responding to therapy; not used with another biologic.
Output (criterion bodies shortened to the key parts):
{"indication_name": "Example Disease", "coverage_status": "addressed", "icd10_codes": [], \
"prescriber_specialties_accepted": ["rheumatologist"], "criteria_sets": [
 {"tier": "<allowed tier>", "therapy_phase": "<initial phase>", "auth_duration_months": null, "auth_duration_unit": null, \
"auth_duration_doses": null, "root": {"node_type": "group", "operator": "ALL", "label": "Initial", "children": [
  {"node_type": "criterion", "criterion_id": "prescriber", "criterion_type": "prescriber_specialty", \
"description": "Prescribed by or in consultation with a rheumatologist", "criticality": "critical", \
"parameters": {"accepted_specialties": ["rheumatologist"]}, "source_quote": "Prescribed by or in consultation with a rheumatologist"},
  {"node_type": "criterion", "criterion_id": "age", "criterion_type": "age_requirement", \
"description": "Age 18 years or older", "criticality": "critical", "parameters": {"age_years_min": 18}, \
"source_quote": "Age 18 years or older"},
  {"node_type": "criterion", "criterion_id": "methotrexate_trial", "criterion_type": "step_therapy", \
"description": "Inadequate response, intolerable side effect, or contraindication to methotrexate", \
"criticality": "critical", "parameters": {"required_regimens": [["methotrexate"]]}, \
"source_quote": "or contraindication to methotrexate"},
  {"node_type": "group", "operator": "ANY", "label": "ONE of the following", "children": [
    {"node_type": "criterion", "criterion_id": "with_methotrexate", "criterion_type": "required_concomitant_therapy", \
"description": "Used in combination with methotrexate", "criticality": "critical", "parameters": {}, \
"source_quote": "Used in combination with methotrexate"},
    {"node_type": "group", "operator": "ALL", "label": "Intolerance and trial", "children": [
      {"node_type": "criterion", "criterion_id": "mtx_intolerance", "criterion_type": "step_therapy", \
"description": "Intolerance to methotrexate", "criticality": "critical", "parameters": {}, \
"source_quote": "Intolerance to methotrexate"},
      {"node_type": "criterion", "criterion_id": "leflunomide_trial", "criterion_type": "step_therapy", \
"description": "A trial of leflunomide", "criticality": "critical", \
"parameters": {"required_regimens": [["leflunomide"]]}, "source_quote": "a trial of leflunomide"}]}]},
  {"node_type": "criterion", "criterion_id": "no_other_biologic", "criterion_type": "combination_exclusion", \
"description": "Not used in combination with another biologic (e.g., Drugone, Drugtwo)", "criticality": "critical", \
"parameters": {"examples": ["Drugone", "Drugtwo"]}, "source_quote": "Not used in combination with another biologic"},
  {"node_type": "criterion", "criterion_id": "dose_limit", "criterion_type": "dosing_per_fda_label", \
"description": "Dose does not exceed 200 mg every 4 weeks", "criticality": "critical", \
"parameters": {"max_dose_mg": 200, "frequency": "every 4 weeks"}, "source_quote": "Dose does not exceed 200 mg"}]}},
 {"tier": "<allowed tier>", "therapy_phase": "<continuation phase>", "auth_duration_months": null, \
"auth_duration_unit": null, "auth_duration_doses": null, "root": {"node_type": "group", "operator": "ALL", \
"label": "Reauthorization", "children": [ ...positive_clinical_response and combination_exclusion criteria, \
plus the dosing criterion again, because the dose limit applies to continuation too... ]}}]}
"""


def _tier_rule(template: dict) -> str:
    vocab = template.get("tier_vocabulary", [])
    if not vocab:
        return 'this payer has no tier distinction -- always use "medically_necessary"'
    return f"exactly one of {vocab}, per the two separate blocks this payer writes per indication"


def _phase_rule(template: dict) -> str:
    vocab = template.get("phase_vocabulary", [])
    if not vocab:
        return "this payer has no initial/continuation split -- emit exactly one criteria_set with therapy_phase=null"
    return f"exactly one of {vocab} per criteria_set"


def _duration_rule(template: dict) -> str:
    convention = template.get("duration_convention")
    if convention == "plan_year":
        return (
            'if the text says "plan year" or gives no explicit number, set '
            'auth_duration_unit="plan_year" and auth_duration_months=null -- NEVER guess 12'
        )
    if convention == "dose_count":
        return 'if the text gives a dose count (e.g. "4 doses"), set auth_duration_unit="dose_count" and auth_duration_doses accordingly'
    return "use the exact number of months/weeks stated in the text; never guess a duration that is not explicitly stated"


def _select_by_shape_and_rule(template: dict) -> tuple[str, str]:
    special_logic = template.get("special_logic", [])
    if "part_b_d_branch" not in special_logic:
        return "", ""
    detail = template.get("special_logic_detail", {}).get("part_b_d_branch", {})
    shape = (
        '3. {"node_type": "select_by", "selector_key": "benefit_part", '
        '"branches": {"part_b": node, "part_d": node}, "notes": "..."} '
        "-- use this ONLY when the text splits a criterion into mutually exclusive "
        "Part B vs Part D requirements; put any waiver/exception footnote text in \"notes\"."
    )
    rule = f"- Part B/D branching: {detail.get('description', '')}"
    return shape, rule



def _special_logic_rules(template: dict) -> str:
    """Pass EVERY special_logic detail the payer profile documents, not only
    part_b_d_branch. Before this, Blue Shield's weight-band / future-dated
    notes sat in the profile and never reached the model."""
    lines = []
    detail = template.get("special_logic_detail", {})
    for key in template.get("special_logic", []):
        if key in ("part_b_d_branch", "cross_policy_formulation_reference"):
            continue  # part_b_d is handled by the select_by shape; cross-policy is not a tree concern
        description = detail.get(key, {}).get("description")
        if description:
            lines.append(f"- {key}: {description}")
    connector = template.get("tree_notes", {}).get("connector_style")
    if connector:
        lines.append(f"- connector style in this payer's documents: {connector}")
    return "\n".join(lines)



def build_criteria_prompt(template: dict, source_text: str | None = None, exclude_sha256: str | None = None) -> str:
    """System prompt for extracting ONE indication. Reference examples come from samples_rr/ (never the same PDF)."""
    select_by_shape, select_by_rule = _select_by_shape_and_rule(template)
    prompt = CRITERIA_SYSTEM_TEMPLATE.format(
        criterion_types=", ".join(CRITERION_TYPES), select_by_shape=select_by_shape,
        tier_rule=_tier_rule(template), phase_rule=_phase_rule(template), duration_rule=_duration_rule(template),
        special_logic_rule="\n".join(x for x in (select_by_rule, _special_logic_rules(template)) if x))
    prompt = prompt.replace("Payer rules for THIS document", PARAMETER_RULES + "\nPayer rules for THIS document", 1)
    block = examples.build_examples_block(source_text, exclude_sha256) if source_text else ""
    return prompt + (block or WORKED_EXAMPLE)
