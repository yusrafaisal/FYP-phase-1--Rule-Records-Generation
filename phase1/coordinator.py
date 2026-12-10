"""PART 5 - COORDINATOR ("agent on top"). Plain code.
draft(pdf, payer) = reader -> extractor -> verifier -> auto-fix mechanical findings (max 2 rounds) -> status per indication.
handle_message(record, text) = decide which indication/node the feedback is about, call fixer, re-verify, return diff."""
