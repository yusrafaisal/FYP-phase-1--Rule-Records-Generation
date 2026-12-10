"""PART 1 - READER.
In : pdf_path, payer_id (uses payer_profiles/<payer>.json)
Out: Document(pages=[{page, text}], sections=[{label, text, pages}], indications=[{id, name, text, pages}])
Rules: normalise odd spaces, keep page numbers, drop boilerplate (references, disclaimer). Code, not model, except one cheap call to list indications for unknown layouts."""
