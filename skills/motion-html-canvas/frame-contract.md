# Motion HTML Canvas Frame Contract

`create_motion_html_canvas` enforces the frame-deck and sandbox contract. When you supply `html` yourself, it
rejects a document that violates the contract and reports the exact violation to fix; fix it and resubmit `html`.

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

## Active Frame Behavior

The host runtime adds:
- `data-active="true"` on the visible frame
- `data-progress` on the root as a 0-1 value for the current frame
- `data-frame-index` on the root as the current zero-based frame index

Design CSS so inactive frames are hidden or visually inert, and active frames are complete and readable on their own.
