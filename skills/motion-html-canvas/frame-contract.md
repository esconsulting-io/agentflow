# Motion HTML Canvas Frame Contract

The generated artifact must be a complete HTML document that follows this contract.

## Required Markup

- Exactly one root element with `data-motion-canvas`.
- One or more child frames with `class="motion-frame"`.
- Each `.motion-frame` must have a positive `data-duration` value in seconds.
- Frame durations must sum to no more than 600 seconds.

Skeleton:

```html
<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Motion Brief</title>
    <style>
      * { box-sizing: border-box; }
      body { margin: 0; min-height: 100vh; }
      [data-motion-canvas] { min-height: 100vh; position: relative; overflow: hidden; }
      .motion-frame { display: none; min-height: 100vh; padding: 48px; }
      .motion-frame[data-active="true"] { display: grid; }
      @media (prefers-reduced-motion: reduce) {
        *, *::before, *::after { animation: none !important; transition: none !important; }
      }
    </style>
  </head>
  <body>
    <main data-motion-canvas data-aspect-ratio="16:9">
      <section class="motion-frame" data-duration="8">...</section>
      <section class="motion-frame" data-duration="12">...</section>
    </main>
  </body>
</html>
```

## Supported HTML

- Inline CSS is supported.
- Keep documents within 512 KB, 128 nesting levels, and 256 attributes per element.
- Google Fonts stylesheet links are supported.
- SVG is supported when embedded inline.
- Data images, data video, data audio, and data fonts are allowed if small enough.

## Unsupported HTML

Do not include:
- `<script>` or `<noscript>`
- iframes, forms, inputs, embeds, objects, or frames
- external images
- CSS `@import`
- remote CSS `url()` or `image-set()`
- SVG `<set>`/`<animate>` targeting `href`
- inline event handlers
- navigation links or behaviors
- same-origin assumptions

## Active Frame Behavior

The host runtime adds:
- `data-active="true"` on the visible frame
- `data-progress` on the root as a 0-1 value for the current frame
- `data-frame-index` on the root as the current zero-based frame index

Design CSS so inactive frames are hidden or visually inert, and active frames are complete and readable on their own.
