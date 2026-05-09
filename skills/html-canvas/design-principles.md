# HTML Canvas Design Principles

Use this reference when the artifact should feel polished rather than merely valid.

## Foundation

- Start from the user's purpose, audience, and decision moment.
- Make the first read obvious in three seconds.
- Put the strongest fact, contrast, or recommendation in the visual hierarchy.
- Prefer one strong composition over many small equal-weight panels.
- Use real labels and grounded details. Do not use placeholder copy.

## Layout

- Fit the artifact in a bounded iframe without horizontal overflow.
- Use `box-sizing: border-box` globally.
- Set stable dimensions for repeated elements so labels and hover/focus states do not resize the layout.
- Use grids for comparison and timelines; use stacked sections for narrative progression.
- Split overloaded content into fewer, clearer groups rather than shrinking text.

## Typography

- Use readable type sizes. Body text should normally stay at or above `14px`.
- Avoid negative letter spacing.
- Use scale for hierarchy, not for decoration.
- Keep headings compact inside panels and sidebars.
- Use uppercase sparingly for labels and short metadata.

## Visual System

- Use a restrained but not one-note palette.
- Avoid dominant purple/purple-blue gradients, beige/tan monotones, dark slate monotones, and brown/orange monotones.
- Use color to encode meaning: risk, momentum, status, category, or priority.
- Use borders, spacing, and typography before heavy shadows.
- Make charts and diagrams legible without relying on hover.

## Data Treatment

- Show the shape of the data, not every possible value.
- Use tables only when exact lookup matters.
- Use timelines for sequence, swimlanes for ownership, scorecards for at-a-glance state, and small multiples for comparison.
- Label uncertainty plainly. Do not beautify unknowns into false confidence.

## Accessibility

- Preserve text contrast.
- Do not communicate state by color alone.
- Prefer semantic elements such as `main`, `section`, `h1`, `h2`, `ul`, `table`, and `figure`.
- Add concise `aria-label` text to decorative-free SVG charts when useful.
