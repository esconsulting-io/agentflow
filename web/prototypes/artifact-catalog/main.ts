import { createApp, type App } from 'vue';
import '@esconsulting-io/acorn-ui-elements/styles.css';
import '../../src/theme.css';
import '../../src/styles.css';
import '../../src/components/agents/agents.css';
import './picker.css';
import Matched from './Matched.vue';
import Split from './Split.vue';
import Grouped from './Grouped.vue';

const variants = [Matched, Split, Grouped];
const stage = document.querySelector<HTMLElement>('#stage')!;
const picker = document.querySelector<HTMLElement>('.proto-picker')!;
const highlight = picker.querySelector<HTMLElement>('.proto-picker-highlight')!;
const items = [...picker.querySelectorAll<HTMLButtonElement>('.proto-picker-item:not(.proto-picker-replay)')];
let current = 0;
let app: App | undefined;
let pendingFrame = 0;

function moveHighlight() {
  const el = items[current];
  highlight.style.width = el.offsetWidth + 'px';
  highlight.style.transform = `translateX(${el.offsetLeft}px)`;
}

function mount(i: number) {
  cancelAnimationFrame(pendingFrame);
  app?.unmount();
  pendingFrame = requestAnimationFrame(() => {
    app = createApp(variants[i]);
    app.mount(stage);
  });
}

function setActive(i: number) {
  if (i < 0 || i >= variants.length) return;
  current = i;
  items.forEach((el, j) => {
    el.toggleAttribute('data-active', j === i);
    if (j === i) el.setAttribute('aria-current', 'true');
    else el.removeAttribute('aria-current');
  });
  moveHighlight();
  const url = new URL(location.href);
  url.searchParams.set('v', String(i + 1));
  history.replaceState(null, '', url);
  mount(i);
}

items.forEach((el, i) => el.addEventListener('click', () => setActive(i)));
window.addEventListener('resize', moveHighlight);

document.addEventListener('keydown', (event) => {
  if (!(event.target instanceof HTMLElement)) return;
  if (/^(INPUT|TEXTAREA|SELECT)$/.test(event.target.tagName) || event.target.isContentEditable) return;
  if (event.defaultPrevented || event.metaKey || event.ctrlKey || event.altKey) return;
  if (event.target.closest('[role="tablist"], [role="listbox"], [role="menu"], [role="dialog"], [role="alertdialog"]')) return;
  const num = Number.parseInt(event.key, 10);
  if (num >= 1 && num <= variants.length) setActive(num - 1);
  else if (event.key === 'ArrowRight') setActive((current + 1) % variants.length);
  else if (event.key === 'ArrowLeft') setActive((current - 1 + variants.length) % variants.length);
  else if (event.key === 'r' || event.key === 'R') mount(current);
});

const requested = Number.parseInt(new URLSearchParams(location.search).get('v') ?? '', 10);
setActive(requested >= 1 && requested <= variants.length ? requested - 1 : 0);
requestAnimationFrame(() => requestAnimationFrame(() => picker.setAttribute('data-ready', '')));
