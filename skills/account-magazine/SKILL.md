---
description: Create a visually rich editorial magazine for an account, contact, or topic. Use when the user asks for an account overview, update, summary as a magazine, visual presentation, or editorial layout. Gathers data from CRM tools and composes a horizontal-swipe HTML magazine rendered inline via the <magazine> tag.
agents:
  - MainAgent
tags:
  - presentation
  - magazine
  - accounts
---

# Account Magazine

Use only tools present in the current tool catalog. Treat every named data or artifact tool below as conditional;
skip unavailable sources and say which evidence could not be gathered instead of implying that capability exists.

Create a roughly 10-page horizontal-swipe editorial magazine as a single self-contained HTML file. Renders in an isolated iframe — Google Fonts, viewport units, horizontal scroll-snap all work.

> [!IMPORTANT]
> Treat the magazine as a visual artifact backed by account data. Resolve the account first, then design around the data that actually exists.

## Phase 1: Data Gathering

Resolve the account first, then gather data. Not all calls are required — adapt based on what data exists and skip tools that return empty results.

**Resolve the account:**
- `search_records(query="AccountName", objects=["accounts"])` — get the account ID

**Core data:**
- `get_account_information(account_id=...)` — returns:
  - Account profile: revenue, healthFlag, customerStartDate, renewalDate, parentAccountId
  - `initiatives` — structured initiative data (JSON)
  - `metrics` — engagement metrics including meeting/email counts (ninetyDaysMeetings, executiveTouchpoints30d, etc.)
  - `key_contacts` (up to 10) — each with `title`, `customFields` (includes `executive` tag), `metrics` (per-contact engagement)
  - `open_opportunities` — pipeline with stages, amounts, close dates
  - `engagement` — recent emails + meetings (last 5 each, 30-day totals)
- `get_account_health(account_id=...)` — health score, risk level, signals, risk factors

**Enrichment (call based on relevance):**
- `account_summary(account_id=...)` — LLM summary + recommendations
- `get_account_activity_timeline(account_id=...)` — chronological email + meeting feed
- `search_meetings(recordName="...", startDateTime=<45 days ago>, endDateTime=<30 days ahead>, externalOnly=true)`
- `company_news(account_id=...)` — news digest
- `list_tasks(account_id=...)` — open tasks
- `email_threads(account_id=...)` — recent threads

Some tools return a `cache_id`. Use it only when the cached result is directly displayable or can be rendered by a magazine chart slot. `get_account_information` does not produce a `cache_id` — derive small inline chart payloads from its data instead of inventing one.

Adjust page count based on available data. Never pad with empty content.

> [!WARNING]
> Do not cram content to hit a page count. Drop low-value material before allowing overflow, overlap, fake stats, or empty decorative pages.

## Phase 2: Choose a Visual Direction

Pick a primary color, display font, and body font that fit the account. Base this on industry, company name, website, brand feel. Every magazine should look different.

**Font pairing** — pick a distinctive display + body pair via Google Fonts:
- Fraunces + Work Sans — editorial, confident
- Archivo Black + Space Grotesk — bold, startup
- Cormorant + IBM Plex Sans — elegant, enterprise
- Manrope (800/400) — clean, SaaS

Not exhaustive — pick others when they fit better.

From your primary color, derive 5-7 distinct background tints for page variety. Cover and back cover always dark (near-black tinted toward brand hue, not pure #000).

Define these CSS variables in `:root` so SVG charts theme correctly: `--text-primary`, `--text-secondary`, `--accent`, `--accent-muted`, `--font-display`, `--font-body`.

## Phase 3: Generate the HTML

Self-contained HTML. All CSS/JS inline, no external deps except the Google Fonts `<link>`. Each page is a `<section class="page">` inside `<div class="magazine">`. Emit pages in order, cover first. If content overflows a page, drop lowest-priority items — never cram, never scroll within a page.

The Google Fonts `<link>` MUST always include `Inter` (alongside the display+body pair you picked) so chart text renders in the same typeface as charts elsewhere in the snc-spa app. Example: `https://fonts.googleapis.com/css2?family=<Display>:wght@400;700&family=<Body>:wght@400&family=Inter:wght@400;700;900&display=swap`.

### Data Visualizations

Include 2-3 data visualizations only when real data supports them (health gauge for health score, bar chart for pipeline stages, sparkline for a numeric trend, donut for a breakdown, word cloud for contact titles). Do not add charts as decoration.

Use magazine `chart-slot` divs, not normal chat XML chart tags like `<bar_chart>`. The backend replaces each slot with inline SVG before the HTML reaches the iframe.

There are two valid data paths:

**Cached chart data** — use `data-ref` only with a real `cr_...` from the current conversation, and only when the cached payload already matches a supported chart shape or known alias:

```html
<div class="chart-slot" data-chart="sparkline" data-ref="cr_abc123"></div>
```

Known aliases: `get_account_health` cache can feed `data-chart="gauge"` via `health_score`; churn-like caches can feed `data-chart="gauge"` via `churn_score` or `data-chart="sparkline"` via `trajectory`.

**Derived inline data** — use `data-values` for small chart-shaped payloads derived from direct tool output, especially `get_account_information`:

```html
<div class="chart-slot" data-chart="bar" data-values='{"items":[{"label":"Discovery","value":3},{"label":"Proposal","value":2}]}'></div>
```

Keep `data-values` tiny and chart-shaped. Use a single-quoted attribute and HTML-escape any apostrophes, ampersands, or angle brackets inside labels. Never paste whole tool results into it. Never invent `cr_...` IDs. If you do not have enough numeric/categorical data, use an editorial big-stat spread or prose instead of a chart.

Supported `data-chart` values and shapes are in [charts/README.md](charts/README.md).

### Spread Catalog

Give each of the ~10 pages its own distinct spread — different background color, layout, and treatment. Think Monocle magazine. Never repeat the same layout on adjacent pages.

1. **Cover** (dark) — account name in massive display type. One tagline max. Typography IS the design.
2. **Hero Stat** — one number at 120px+ filling the viewport. Full-bleed solid color.
3. **Dark/Midnight** — near-black bg, white text, high contrast. Key numbers at 100px+.
4. **Split** — 50/50 or 60/40 left/right color blocking. Edge-to-edge, no gaps.
5. **Accent Stamp** — brand color fills the background. Bold editorial callout.
6. **Terminal** — dark bg, monospace type, green/amber accent. Activity feeds, timelines.
7. **Academic Drop-Cap** — large drop cap, serif editorial layout, cream bg. Narrative content.
8. **Quadrant Grid** — 2×2 panels filling the viewport. Contacts, metrics, pipeline.
9. **Big-Stat Finish** — one massive closing stat. Full-bleed dark or brand-colored.
10. **Back Cover** (dark) — account name, date, one line. Bookend with cover.

### Design Rules

- 100vw × 100vh pages, horizontal scroll-snap, no vertical scrolling
- Full-bleed edge-to-edge layouts only. No padded cards floating on backgrounds
- Split layouts (left/right color blocking), viewport-filling grids, 2×2 quadrants
- Key stats rendered at 100px+ font size as visual anchors
- Dark panels on 3+ pages for contrast. Cover and back cover are dark
- Each page a different background tint. Nav dots at bottom. Arrow key support
- High contrast on dark pages — white or near-white text only, no muted colors on dark
- NOTHING overlapping. No text on text, no elements stacked. If large display type and body text are on the same page, they must have generous vertical separation (40px+ margin-bottom). Size display text to fit its container without overflowing into adjacent elements
- 10vh bottom padding
- No floating cards. No padding boxes
- No small fonts anywhere — minimum body text 16px (1rem), labels 14px+
- All font sizes use `clamp()` — never fixed px/rem
- Never use: Inter/Roboto/Arial for display *(charts excepted — see [charts/README.md](charts/README.md))*, pure #000 backgrounds, purple gradients, bounce easing, gradient text on headings
- CSS gotcha: `-clamp()` is silently ignored — use `calc(-1 * clamp(...))`

### Base CSS (include in every magazine `<style>`)

```css
*, *::before, *::after { margin:0; padding:0; box-sizing:border-box; }
html, body { height:100%; overflow:hidden; }
.magazine { display:flex; width:100%; height:100vh; height:100dvh; overflow-x:auto; overflow-y:hidden; scroll-snap-type:x mandatory; scroll-behavior:smooth; -webkit-overflow-scrolling:touch; }
.page { min-width:100vw; width:100vw; height:100vh; height:100dvh; overflow:hidden; scroll-snap-align:start; display:flex; flex-direction:column; position:relative; flex-shrink:0; }
.page-content { flex:1; display:flex; flex-direction:column; justify-content:center; max-height:100%; overflow:hidden; padding:clamp(2rem, 5vw, 5rem); padding-bottom:10vh; }

:root {
  --title-size: clamp(3rem, 8vw, 7rem);
  --h2-size: clamp(1.75rem, 4vw, 3.5rem);
  --h3-size: clamp(1.25rem, 2.5vw, 2rem);
  --body-size: clamp(1rem, 1.5vw, 1.25rem);
  --label-size: clamp(0.875rem, 1.2vw, 1rem);
  --stat-size: clamp(4rem, 12vw, 10rem);
  --content-gap: clamp(1.5rem, 3vw, 3rem);
  --ease-out-expo: cubic-bezier(0.16, 1, 0.3, 1);
}

.stat-number { font-size:var(--stat-size); font-weight:900; line-height:1; letter-spacing:-0.03em; }
.stat-label { font-size:var(--label-size); text-transform:uppercase; letter-spacing:0.1em; margin-top:0.5em; }

.split-layout { display:grid; grid-template-columns:1fr 1fr; height:100vh; height:100dvh; }
.split-layout.split-60-40 { grid-template-columns:3fr 2fr; }
.split-layout.split-40-60 { grid-template-columns:2fr 3fr; }
.split-panel { display:flex; flex-direction:column; justify-content:center; padding:clamp(2rem, 5vw, 5rem); padding-bottom:10vh; }

.quad-grid { display:grid; grid-template-columns:1fr 1fr; grid-template-rows:1fr 1fr; height:100vh; height:100dvh; }
.quad-cell { display:flex; flex-direction:column; justify-content:center; padding:clamp(1.5rem, 3vw, 3rem); }

.reveal { opacity:0; transform:translateY(30px); transition:opacity 0.6s var(--ease-out-expo), transform 0.6s var(--ease-out-expo); }
.page.visible .reveal { opacity:1; transform:translateY(0); }
.reveal:nth-child(1){transition-delay:0.1s} .reveal:nth-child(2){transition-delay:0.2s}
.reveal:nth-child(3){transition-delay:0.3s} .reveal:nth-child(4){transition-delay:0.4s}

.nav-dots { position:fixed; bottom:clamp(12px, 2vh, 24px); left:50%; transform:translateX(-50%); display:flex; gap:8px; z-index:100; padding:6px 12px; border-radius:20px; background:rgba(0,0,0,0.3); backdrop-filter:blur(8px); }
.nav-dot { width:8px; height:8px; border-radius:50%; border:none; padding:0; cursor:pointer; background:rgba(255,255,255,0.4); transition:all 0.3s ease; }
.nav-dot.active { background:#fff; transform:scale(1.3); }

@media (max-height:700px) { :root { --title-size:clamp(2rem, 6vw, 4rem); --stat-size:clamp(3rem, 10vw, 6rem); } }
@media (max-height:500px) { :root { --title-size:clamp(1.5rem, 5vw, 3rem); --stat-size:clamp(2.5rem, 8vw, 4rem); } .nav-dots{display:none} }
@media (max-width:600px) { .split-layout{grid-template-columns:1fr;} .quad-grid{grid-template-columns:1fr; grid-template-rows:repeat(4,auto);} }
@media (prefers-reduced-motion:reduce) { *,*::before,*::after{animation-duration:0.01ms!important;transition-duration:0.2s!important} .magazine{scroll-behavior:auto} }
```

### JS Controller (include at end of body)

```javascript
class M{constructor(){this.c=document.querySelector('.magazine');this.p=document.querySelectorAll('.page');this.i=0;this.o();this.k();this.t();this.d()}o(){const o=new IntersectionObserver(e=>{e.forEach(x=>{if(x.isIntersecting){x.target.classList.add('visible');const i=Array.from(this.p).indexOf(x.target);if(i>=0){this.i=i;this.u()}}})},{root:this.c,threshold:0.5});this.p.forEach(p=>o.observe(p))}k(){document.addEventListener('keydown',e=>{if(e.key==='ArrowRight'||e.key===' '){e.preventDefault();this.g(this.i+1)}else if(e.key==='ArrowLeft'){e.preventDefault();this.g(this.i-1)}})}t(){let sx;this.c.addEventListener('touchstart',e=>{sx=e.touches[0].clientX},{passive:true});this.c.addEventListener('touchend',e=>{if(sx===undefined)return;const dx=e.changedTouches[0].clientX-sx;sx=undefined;if(Math.abs(dx)>50){this.g(this.i+(dx<0?1:-1))}})}g(i){const t=this.p[Math.max(0,Math.min(i,this.p.length-1))];if(t)t.scrollIntoView({behavior:'smooth',inline:'start'})}d(){const n=document.createElement('nav');n.className='nav-dots';this.p.forEach((_,i)=>{const d=document.createElement('button');d.className='nav-dot'+(i===0?' active':'');d.setAttribute('aria-label','Page '+(i+1));d.addEventListener('click',()=>this.g(i));n.appendChild(d)});document.body.appendChild(n);this.dots=n.querySelectorAll('.nav-dot')}u(){if(!this.dots)return;this.dots.forEach((d,i)=>d.classList.toggle('active',i===this.i))}}new M;
```

## Phase 4: Emit

Wrap the HTML in `<magazine>...</magazine>` tags.

```
<magazine>
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <link href="GOOGLE_FONTS_URL" rel="stylesheet">
  <style>/* base CSS + account :root + page styles */</style>
</head>
<body>
  <div class="magazine">
    <section class="page"><!-- Cover --></section>
    <section class="page"><!-- Page 2 --></section>
    <!-- ... -->
  </div>
  <script>/* controller */</script>
</body>
</html>
</magazine>
```
