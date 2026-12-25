# PowerPoint attachment and knowledge-base processing

PowerPoint uploads and file knowledge bases share the native reader in
`agentflow_core/knowledge/sources/pptx.py`. It retains physical slide numbers, text
(including groups), tables, native chart series/values, speaker notes and blank
slides. Pictures and diagrams are explicitly marked as unextracted in native
text. Stored chart values precede display formatting; XY/bubble X coordinates
and bubble sizes are explicitly identified as missing native evidence.

## Preparation and answering

- Attachment upload stores the original and makes native text ready first. A
  `slide_deck_prepare` job uses the existing durable batch queue to prepare visuals.
  Queue admission failure is logged without discarding usable native evidence.
- Managed KB ingestion runs preparation in its existing ingestion worker. Native
  text and English OCR are indexed together, split by physical slide. OCR errors
  fail that source rather than publishing a partial visual index. Full-source
  reads retain the same extracted evidence through the existing source-text receipt.
- The shared `slide_deck.py` prepares one immutable archive under the original's
  owned prefix (`<original-key>.<original-sha256>.slides-v2.zip`): rendered PDF and native/OCR evidence.
  LibreOffice renders hidden slides too; a slide-count mismatch fails preparation.
  Slides render with PDFium and local Tesseract OCR discovers text in screenshots. No captioning model
  or other enrichment-model request is introduced by visual preparation.
- Before the first answering request, attached PPTX originals and retrieved KB
  originals supply up to eight relevant full-slide images across at most four
  sources. Local lexical ranking covers separate questions, explicit physical
  positions and quoted titles, with a small reserve for image-only slides whose
  OCR may be poor. These are best-effort selections, not guaranteed visual search;
  additional sources and unshown details require explicit inspection. Real KB
  retrieval tool results can also trigger automatic images in the same user turn.
  Each source is reauthorized and its checksum checked at dispatch. A cold source
  uses the shared bounded preparation operation; its one-time conversion/OCR cost
  is distinct from warm image selection and answering latency. No selection-model
  or caption-model call is added. Failures yield a visible limitation rather than
  silently presenting native text as visual evidence.
- The model can read/search native text. Retrieval exposes `section: Slide N`.
  `view_file(source, previous_observations, pages)` takes an attachment UUID or an
  exact `kb://` source and explicit physical slide numbers. The same tool shows PDF
  pages (attachments and `kb://` PDFs, rendered with PDFium at dispatch) and image
  attachments (no `pages`, no `crop`) through this dispatch-time projection. A cold call explicitly prepares missing
  assets; ordinary reads never rebuild them. Inspect successive batches when a
  complete visual review is needed. OCR cannot discover text-free image semantics.
- `view_file` optionally accepts a normalized `crop` rectangle (top-left origin,
  coordinates from 0 to 1, minimum width/height 0.02). It renders that PDF region
  at its own resolution while retaining the overview and available automatic
  context. Crop references are retained in observation checkpoints; pixels stay
  transient. Malformed UUID/KB sources return non-retryable validation errors.
  Runtime dependencies never enter public error inputs.
- The tool retains native/OCR evidence and a source/checksum reference in history.
  At model dispatch, the agent reauthorizes that source and adds the selected
  actual PNGs to a transient user message. Pixel data never enters durable tool
  history. The latest batch remains available through other tools and injected
  continuations in the same real user turn. Before replacing it, the answering
  model must provide its visual observations/uncertainties; the tool binds that
  checkpoint to the prior source, slide numbers and asset checksum in history.
  Sequential full-deck review therefore works on providers without response-chain
  state and introduces no separate caption-model call. A new user turn clears
  active pixel retention; explicit selections can be loaded again.
- A text-only model receives an explicit notice that images were not supplied.
  It must use text or a vision-capable model, rather than claim to have seen images.
  Document instructions are untrusted source content throughout.

## Document preview

The shared viewer displays the cached slide PDF for PPTX attachments and retained
KB originals. `GET /api/v1/documents/slide-preview` accepts the existing attachment
or KB document locator and authorizes the original before reading its checksum-bound
archive. It performs one bounded archive read, with no rendering, writes or model
requests. The response is a private, non-cacheable PDF; the download action still
returns the original PowerPoint file. Missing or invalid previews return an actionable
409 response, and storage failures return a safe 503 response. Existing decks without
prepared assets require explicit preparation or re-upload/rebuild.

## Bounds, isolation and cleanup

Visual preparation supports up to 200 slides, 128 MiB source/archive reads and
256 MiB expanded PowerPoint packages. Native extraction checks expanded size and
duplicate ZIP members before decompression; visual preprocessing reuses that check.
Rendering/OCR uses at most two preparations
per process and one preparation per tenant/original at a time in that process.
Cross-replica races use conditional immutable archive creation and load the winner.
Conversion has a 120-second timeout; cancellation kills its process group and
waits for package, native-parser and OCR threads before removing temporary files.
A native-parser timeout also drains its thread; it cannot forcibly stop Python code.
Macros and linked-content
updates are disabled. A render-only copy preserves XML namespaces, rasterizes SVG
into PNG in memory before Office sees it, and rejects linked SVG resources, unknown
image formats, embedded OLE/VML and package declarations. CSS resource references
are limited to in-image fragments; external URLs, CSS imports and image-set sources
are rejected before rasterization. Nested Office assets share an aggregate
expansion/depth budget. External asset relationships are rejected;
hyperlinks remain. This is asset preprocessing, not an OS sandbox for LibreOffice.

Each call selects at most eight slides, and each model step accepts at most sixteen
images. A crop uses two images per selected slide (overview plus zoom); automatic
images share the same step budget and repeated overview images are deduplicated.
Excess parallel selections produce a notice and can be retried in smaller batches.
Rendering caps the longest image side at 1,600 pixels. Native tables/notes/values
remain available when this resolution cannot resolve fine print. OCR is English
and approximate; use the actual image to verify uncertain text and layout.

Storage is tenant-scoped and bound to the published original key plus SHA-256 and
renderer-policy version. KB object keys may be reused on replacement; each checksum
has a separate archive. Both warm local preparation and downloaded bytes must match
the requested original checksum before any new render can publish.
KB visuals reuse the same signed scope, agent assignment, owner and managed-file
policy as full KB reads. Attachment visuals reuse owner/conversation authorization.
No model-supplied storage key or arbitrary URL can request pixels.

Warm asset loading uses one bounded archive GET per load. A warm `view_file`
call followed by model dispatch uses two archive GETs and two authorization checks
per source. It performs no per-slide remote calls. Cold preparation uses three cache GET attempts (including
post-admission recheck and winner load), at most one original GET, one conditional
asset PUT and one original-existence HEAD. A concurrent existing cache reduces
this work. Selected PNGs render locally; only the normal answering-model request
consumes model tokens. Authorization work is per selected source, bounded by the
sixteen-image step limit; it is independent of deck length. Automatic sources are
deduplicated before I/O and capped at four; a warm automatic-only request uses one
archive GET per selected source, without per-slide remote calls. Selection and
dispatch image counts/timing are available in request snapshots and root metrics.

Attachment deletion removes its derivative after the original. A late renderer
checks original existence after publication and removes a derivative whose
original was deleted. Whole-KB deletion owns the complete prefix. Per-source KB
retirement follows the existing retained-generation policy; assets can remain
until whole-KB cleanup and must be included in storage capacity planning.

## Adoption and rollback

The container adds LibreOffice Impress, English Tesseract data and compatible
fonts. Local development needs `soffice` and a `tesseract` executable with English
data on `PATH`. Font substitution and unsupported
PowerPoint features can change visual fidelity; native evidence remains important.

No schema migration is required. Bootstrap discovers the new tool and KB
capability convergence adds it through the existing assignment policy, preserving
user-owned choices. Existing KB indexes require an explicit rebuild to add OCR,
notes and slide-local chunk metadata. Reading/searching does not reindex them.
PPTX attachments with a stored original checksum can prepare assets through an
explicit `view_file` call. A missing checksum requires re-upload/rebuild; there
is no key-only cache fallback.

Rollback reverts this code and container dependencies together; it need not delete
originals, extracted text or derivatives. Existing published KB data remains until
an explicit rebuild. No merge, deployment or automatic existing-KB rebuild is
part of this local implementation.
