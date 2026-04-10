# Documentation Source of Truth

## Canonical Sources
- `docs/**/*.mdx` are the authored documentation pages.
- `docs/openapi.json` is the canonical API contract.
- `agentflow/*.py` is the canonical Python SDK behavior.
- `AGENTS.md` and `.cursor/rules/*.mdc` are the canonical contributor/agent instructions.

## Generated Outputs
- `docs/site/docs/**/*.md` are generated from MDX by `docs/build_site.py`.
- `docs/site/site/**` are static site build artifacts.

Generated outputs must not be edited by hand. Update sources first, then regenerate.

## Update Workflow
1. Edit source docs (`*.mdx`) and/or code.
2. Regenerate API endpoint index:
   - `python3 scripts/docs/update_api_reference_index.py`
3. Regenerate site docs:
   - `python3 docs/build_site.py`
4. Run consistency checks:
   - `python3 scripts/docs/check_docs_consistency.py`
   - `python3 scripts/docs/update_api_reference_index.py --check`

## CI Gates
CI validates:
- high-risk stale doc patterns (`check_docs_consistency.py`)
- API reference index sync with OpenAPI (`update_api_reference_index.py --check`)
