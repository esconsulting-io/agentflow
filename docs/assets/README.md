# Visual assets

Graphics for the repository README and the documentation site, in the ES Consulting brand style.

| Asset | Use |
|---|---|
| [AgentFlow logo on ink](brand/agentflow-logo-on-ink.svg), [on paper](brand/agentflow-logo-on-paper.svg) | Dark and light backgrounds |
| [ES Consulting logo on ink](brand/es-consulting-logo-on-ink.svg), [on paper](brand/es-consulting-logo-on-paper.svg) | Dark and light backgrounds |
| [README hero](brand/hero.png), [mobile](brand/hero-mobile.png) | Top of the README |
| [Architecture overview](diagrams/architecture.png), [mobile](diagrams/architecture-mobile.png) | README architecture section |

The logos are the supplied company artwork. Do not recolor, stretch or redraw them. The code license does not grant
trademark rights in the AgentFlow or ES Consulting names and logos.

## Editing the graphics

Edit [`source/hero.html`](source/hero.html) or [`source/architecture.html`](source/architecture.html); each holds both the
desktop and mobile layouts. Then run [`docs/assets/source/render.sh`](source/render.sh), which needs Google Chrome and
network access for the Geist fonts. When a diagram changes, update its alternative text in the root `README.md` too.
