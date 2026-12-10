"""PART 4 - FIXER.
In : record + (report finding OR staff feedback text) + target indication
Out: Proposal(patch, diff) -> staff accept -> new version saved in runs/.
Guards: only the target nodes may change; verbatim text and pages restored from the PDF; schema re-validated; verifier re-run."""
