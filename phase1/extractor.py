"""PART 2 - EXTRACTOR.
In : one indication (from reader) + payer profile + 1-2 sample records
Out: criteria sets (tier/phase) as ALL/ANY/select_by trees; each criterion = model-chosen quote id, code fills exact text + page.
Rules: model never retypes policy text; fixed shapes per criterion type (step_therapy, dosing, combination_exclusion...)."""
