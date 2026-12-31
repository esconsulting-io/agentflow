# Presentation

Use one deck tag containing title and document. The document is OpenPresentation (OPF 0.40), the same object accepted by preview_presentation. No JavaScript or Markdown fences. Escape literal angle brackets in JSON strings as \u003c or \u003e.

<deck>{"title":"Harbor review","document":{"design":{"theme":"studio"},"slides":[{"id":"opening","layout":"cover","title":"Harbor review","subtitle":"Operations meeting"}]}}</deck>

Use 1–60 slides, unique stable string ids, optional plain string notes and a title of 1–160 characters. Never supply snapshots. For a saved visual use an image block with src "artifact:art_..." from this conversation and descriptive alt. No filesystem paths, external sources or assets manifest. For native editable data use a chart or table block. To revise an existing presentation, update its document in place.

Runtime contract

- Call preview_presentation(topic="index") for native OPF definitions and manuals. Use a manual name to list its section keys and a key to read that section. Use topic="Slide", "Chart", "Design" or any exact definition name for its schema. Follow local source restrictions even if upstream schemas allow URLs.
- Call preview_presentation(topic="images") to locate uploaded PNG or JPEG assets including brand files. Use the exact file:UUID as image.src or artifact:art_ID for an existing generated image. Never assume image generation is configured. Preview resolves images and converts supported data references into native elements.
- After previewing, inspect images, checks and font_substitutions. Reuse preview_id with start for another page or patch with format json_patch and operations relative to the OPF root (for example /slides/0/title). Each result identifies a frozen revision for one hour in this conversation.
- Publish the inspected revision with <deck>{"title":"Actual title","document":{"preview_id":"RETURNED_ID"}}</deck>. For edits, read the existing artifact, preview its edited document and use update_artifact with its current expected_content_hash and content containing title and document.preview_id. Keep the same artifact. Only resend the full OPF when preview_id is null.
- find_presentation_images() lists brand assets and reference presentations. Inspect the closest reference with preview_presentation(reference=the returned key) before composing. References are visual guidance only. Never import them as images. import_presentation_image(source=...) copies a chosen key into this conversation. Inspect the picture first with preview_presentation(image_src="file:UUID"). Use the same inspection for existing conversation files.
- When a new visual is needed and generation is authorized, check list_models(kind="image_generation") and use generate_image. Inspect its file via image_src="file:"+image_file_id. If no model is available use existing resources or native OPF. Do not send brand material to an external search service.
- For Acorn vector icons request topic="icons" then topic="icon:NAME". Use the returned shape directly inside an entry in slide.shapes. Its stroke color and width are editable.
- Use slide.shapes for free positioning. x, y, width and height are fractions of the slide. layer is back or front and later items in each layer draw on top. Consult OverlayShape, Shape, Composition and ContentPayload for geometry, groups and editable text.
- For full bleed use slide.design.background.image. Use image.fit="cover" with focus={x,y} for cropping, "contain" to show the whole picture and image.shape for a preset mask. Consult BackgroundImage, OverlayImage and Picture for the settings allowed at each position.
- Use mixed string and formatted runs in a text array. Look up rich-text, chart-options, chart-table-data, diagrams and shapes for native editable content. Keep charts, diagrams and text native when possible.
