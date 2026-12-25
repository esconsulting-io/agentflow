# Droid Sans Fallback

CJK fallback font that `agentflow_core/attachments/pdf_export.py` embeds (subset by ReportLab) for Chinese, Japanese,
and Korean runs in exported report PDFs.

- Font: Droid Sans Fallback Regular, Copyright (C) 2008 The Android Open Source Project
- License: Apache License 2.0 (`LICENSE.txt`)
- Build: the copy MuPDF distributes as its `cjk` builtin font (PyMuPDF 1.28.2, `pymupdf.Font("cjk").buffer`);
  its `name` table carries only the family and style records
- SHA-256: `ee38813ea00c3e32add4268fff7fff9e39417b4913cb13be2415164a47807cc2`

To update, replace `DroidSansFallback.ttf` with another Apache-2.0 build, update the checksum above, and rerun
`tests/unit/framework/test_pdf_export.py`.
