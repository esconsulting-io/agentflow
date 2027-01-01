# Presentation preview

The AgentFlow Docker image installs this worker automatically. For a source checkout, install Node 24 and run `npm ci --ignore-scripts --prefix presentation-engine && npm run --prefix presentation-engine apply-font-patch` from the repository root. Wheel deployments include the worker in `share/agentflow/presentation-engine`. Install its dependencies with the same npm commands and set `AGENTFLOW_PRESENTATION_ENGINE` to the installed directory.

The author passes an OPF document or a conversation-scoped execute_code artifact ID (code_result_id) to preview_presentation and saves the inspected revision by preview_id. Code runs only through the existing sandbox tool. Preview reads its stored JSON result and applies the same document and asset validation as direct input. The author can patch that revision and render again. Request topic=index for native schema names and manuals. Request a manual name for its section keys, then a key for the section text. Node validates the document and renders up to four PNGs per preview. It receives JSON on stdin. Acorn draws slides from OPF in the browser and exports editable PPTX on demand. Conversation images and supported data figures resolve during preview and in the viewer. Images use file references scoped to the conversation.

Keep the OPF, Gallery and renderer versions aligned with web/package.json. When updating fonts, update web/public/THIRD_PARTY_NOTICES.txt. Verify the visual reference gallery and saved-deck interactions from the repo root with

    uv run pytest tests/unit/framework/test_presentation_artifact.py
    cd web && pnpm exec playwright test --config=playwright.local.config.ts chat-deck.spec.ts

The bundled vector paths come from Acorn's Tabler sprite. Refresh the sprite
and its license together after an Acorn icon update, from the repository root.

    cp web/node_modules/@es-agentflow/acorn-ui-elements/dist/{tabler-icons.svg,TABLER-LICENSE.txt} presentation-engine/

## Visual references

In Brand → Brand library → Reference presentations, upload a self-contained PPTX (up to 16 MB, 1–60 visible slides). Upload requires LibreOffice Impress on the API host. The tenant stores a rendered PDF with slide colors, typefaces and object frames. The original PowerPoint is discarded. Hidden slides and notes are excluded. Only share examples whose visible contents may be shown to workspace agents and the configured model.

Use a key from find_presentation_images().references with preview_presentation(reference=key). Omitting start samples up to four pages across the deck. Setting start selects consecutive pages. Use reference="gallery" for the bundled visual examples. Pass a returned key as compare_with in overview to include its contact sheet alongside the draft, without modifying the document. Reference previews cannot be published by preview_id. Removing a reference prevents future lookup but does not retract previous model calls.

Use Reusable templates only for slides and assets approved for reuse. This opt-in also stores editable OPF and embedded artwork. Select a page with start, import the desired artwork with import_presentation_image and patch the example to create an independent draft. Use ordinary references for visual guidance alone.

Check the composition across slides with view="overview". Use view="powerpoint" on the draft to inspect its exported pages in LibreOffice before saving. Page through longer decks with start. Verify the actual browser download separately when changing the viewer or export dependencies.
