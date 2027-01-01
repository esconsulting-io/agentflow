# Presentation

Publish one deck tag with title and the final document.preview_id. The document is OpenPresentation (OPF 0.40), the same object accepted by preview_presentation. No JavaScript or Markdown fences. Escape literal angle brackets in JSON strings as \u003c or \u003e.

<deck>{"title":"Harbor review","document":{"preview_id":"RETURNED_ID"}}</deck>

Use 1–60 slides, unique stable string ids, optional plain string notes and a title of 1–160 characters. Never supply snapshots. Give pictures descriptive alt text. No filesystem paths, external sources or assets manifest. For native editable data use a chart or table block. To revise an existing presentation, update its document in place.

Runtime contract

- Call preview_presentation(topic="index") for native OPF definitions and manuals. Use a manual name to list its section keys and a key to read that section. Request a definition or property by name, or combine up to six in one call, e.g. topic="Chart.highlight,Chart.axes,ChartSeries,Chart.dataLabels". Follow local source restrictions even if upstream schemas allow URLs.
- Call preview_presentation(topic="images") to locate uploaded PNG or JPEG assets including brand files. Use the exact file:UUID as image.src or artifact:art_ID for an existing generated image. Never assume image generation is configured. Preview resolves images and converts supported data references into native elements.
- After previewing, inspect images, checks and font_substitutions. Reuse preview_id with start for another page or patch with format json_patch and operations relative to the OPF root (for example /slides/0/title). Each result identifies a frozen revision for one hour in this conversation.
- For edits, read the existing artifact, preview its edited document and use update_artifact with its current expected_content_hash and content containing title and document.preview_id. Keep the same artifact. Only resend the full OPF when preview_id is null.
- Use up to 24 unique images (4 MB per file, 32 MB combined). import_presentation_image(source=...) copies a chosen key into this conversation. Inspect the picture first with preview_presentation(image_src="file:UUID"). Use the same inspection for existing conversation files.
- When a new visual is needed and generation is authorized, check list_models(kind="image_generation") and use generate_image. Inspect its file via image_src="file:"+image_file_id. If no model is available use existing resources or native OPF. Do not send brand material to an external search service.
- For Acorn vector icons request topic="icons" then topic="icon:NAME". Use the returned shape directly inside an entry in slide.shapes. Its stroke color and width are editable.
- Compose freely with slide.shapes. Positions and sizes are fractions of the slide. Back and front layers draw in array order within each layer. For custom editable vectors use SVG path data, not SVG files. Look up OverlayShape, ShapePath, Shape.opacity, Gradient and Shape.shadow.
- For full bleed use slide.design.background.image. For crops, masks, overlays and transparency check ImageBackground, OverlayImage and Picture for the chosen placement. Use fit="cover" with focus={x,y} or "contain" for the whole image.
- Use TextRun for mixed type, OverlayShape.letterSpacing and OverlayShape.lineHeight for spacing. Native charts, diagrams and tables stay editable where supported. Manuals include rich-text, shapes, diagrams, chart-options and chart-table-data.
