# Motion HTML Canvas Animation Patterns

Use motion sparingly. The goal is pacing and comprehension, not spectacle.

## Reliable Patterns

### Reveal Stack

Good for three-part arguments or recommendations.

```css
.motion-frame[data-active="true"] .reveal {
  animation: lift-in 600ms ease both;
}
.motion-frame[data-active="true"] .reveal:nth-child(2) { animation-delay: 140ms; }
.motion-frame[data-active="true"] .reveal:nth-child(3) { animation-delay: 280ms; }
@keyframes lift-in {
  from { opacity: 0; transform: translateY(16px); }
  to { opacity: 1; transform: translateY(0); }
}
```

### Progress Rail

Good for timelines and phased plans.

```css
.rail-fill {
  transform-origin: left;
  transform: scaleX(0);
}
.motion-frame[data-active="true"] .rail-fill {
  animation: fill-rail 1800ms ease-out both;
}
@keyframes fill-rail {
  to { transform: scaleX(1); }
}
```

### Number Pulse

Good for highlighting one metric without making the whole frame busy.

```css
.metric {
  transform: scale(0.96);
}
.motion-frame[data-active="true"] .metric {
  animation: metric-pop 700ms cubic-bezier(.2,.8,.2,1) both;
}
@keyframes metric-pop {
  60% { transform: scale(1.04); }
  100% { transform: scale(1); }
}
```

### Map-Like Path Without Map Libraries

For V1, approximate spatial or route stories with inline SVG rather than external JS.

```html
<svg viewBox="0 0 640 280" role="img" aria-label="Expansion path from support workflow to executive reporting">
  <path class="route" d="M60 220 C180 80 320 250 460 90 S580 120 600 60" />
  <circle cx="60" cy="220" r="8" />
  <circle cx="600" cy="60" r="8" />
</svg>
```

```css
.route {
  fill: none;
  stroke: currentColor;
  stroke-width: 6;
  stroke-linecap: round;
  stroke-dasharray: 720;
  stroke-dashoffset: 720;
}
.motion-frame[data-active="true"] .route {
  animation: draw-route 1800ms ease-out both;
}
@keyframes draw-route {
  to { stroke-dashoffset: 0; }
}
```

## Avoid

- Constant background animation that competes with text.
- Tiny animated labels.
- Motion that hides the key point until the final second.
- Large CSS systems copied across frames when a simpler composition works.
- Repeated card grids with identical animation delays.
