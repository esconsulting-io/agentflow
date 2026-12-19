import { createApp, h } from 'vue';
export { registerMessageScroller } from '@esconsulting-io/acorn-ui-elements';

export function probeDevelopmentWarnings(target: HTMLElement) {
  const app = createApp({ props: { count: Number }, render: () => h('span', 'Runtime probe') }, { count: 'invalid' });
  app.mount(target);
  app.unmount();
}
