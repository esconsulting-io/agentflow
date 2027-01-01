import { afterEach, expect, test, vi } from 'vitest';
import { createApp, defineComponent, getCurrentInstance, h, inject, nextTick, onBeforeUnmount, ref } from 'vue';
import type { ChatWorkspaceArtifact } from '@es-agentflow/acorn-ui-elements';
import type { ChatArtifactSelection } from '../src/lib/live-chat.js';
import { createVueArtifactRendererBridge, type ChatArtifactRendererContext, type ChatArtifactRenderers } from '../src/lib/vue-artifact-renderers.js';

const selection = (summary = 'First version', id = 'brief'): ChatArtifactSelection => ({
  ref: { id, type: 'project_brief', title: 'Project brief', state: 'ready' }, status: 'ready',
  value: { id, type: 'project_brief', title: 'Project brief', content: { summary }, generating: false },
});
const fallback: ChatWorkspaceArtifact = { id: 'brief', title: 'Project brief', status: 'ready' };
const disposers: (() => void)[] = [];
afterEach(() => { for (const dispose of disposers.splice(0)) dispose(); document.body.replaceChildren(); });

test('unknown types, inherited registry entries and non-ready selections retain the default renderer', () => {
  const renderer = vi.fn(() => h('p', 'Host content'));
  const registry = Object.create({ project_brief: renderer }) as ChatArtifactRenderers;
  const bridge = createVueArtifactRendererBridge(() => registry); disposers.push(bridge.dispose);
  expect(bridge.project('conversation', selection(), false, fallback, () => {})).toBe(fallback);
  const ownBridge = createVueArtifactRendererBridge(() => ({ project_brief: renderer })); disposers.push(ownBridge.dispose);
  expect(ownBridge.project('conversation', { ...selection(), status: 'loading' }, false, fallback, () => {})).toBe(fallback);
  const failed = { ...fallback, status: 'error' as const, message: 'Backend denied this artifact' };
  expect(ownBridge.project('conversation', selection(), false, failed, () => {})).toBe(failed);
  const mismatch = selection(); mismatch.value!.id = 'foreign-artifact';
  expect(ownBridge.project('conversation', mismatch, false, fallback, () => {})).toMatchObject({ status: 'error', retryable: false });
  expect(renderer).not.toHaveBeenCalled();
});

test('Vue state survives content updates, inherits the host app context, and disposes on selection change', async () => {
  let mounted = 0, unmounted = 0;
  let lastContext: ChatArtifactRendererContext | undefined;
  const close = vi.fn();
  const Component = defineComponent({
    props: { summary: String, canWrite: Boolean },
    setup(props) {
      mounted++;
      onBeforeUnmount(() => unmounted++);
      const count = ref(0), supplied = inject('artifact-host-label');
      return () => h('section', [h('p', props.summary), h('span', String(supplied)),
        h('button', { onClick: () => count.value++ }, `Details ${count.value}`),
        h('button', { disabled: !props.canWrite }, 'Save')]);
    },
  });
  const registry: ChatArtifactRenderers = { project_brief: context => {
    lastContext = context;
    return h(Component, { summary: (context.artifact.content as { summary: string }).summary, canWrite: context.canWrite });
  } };
  let bridge!: ReturnType<typeof createVueArtifactRendererBridge>;
  const host = createApp(defineComponent({ setup() {
    bridge = createVueArtifactRendererBridge(() => registry, getCurrentInstance()!.appContext);
    return () => h('main');
  } }));
  host.provide('artifact-host-label', 'From the host');
  host.mount(document.createElement('div'));
  disposers.push(() => { bridge.dispose(); host.unmount(); });
  const element = document.createElement('div'), actions = document.createElement('div'); document.body.append(element);
  const first = bridge.project('conversation', selection(), true, fallback, close)!;
  expect(first.body?.kind).toBe('prepared');
  if (first.body?.kind !== 'prepared') throw Error('Missing host renderer');
  const dispose = first.body.mount(element, actions);
  expect(element.textContent).toContain('From the host');
  element.querySelector('button')!.click(); await nextTick();
  const second = bridge.project('conversation', selection('Updated content'), false, fallback, close)!;
  expect(second.body?.kind === 'prepared' && second.body.mount).toBe(first.body.mount);
  await nextTick();
  expect(element.textContent).toContain('Updated content');
  expect(element.textContent).toContain('Details 1');
  expect(element.querySelectorAll('button')[1]!.disabled).toBe(true);
  expect(mounted).toBe(1);
  const context = lastContext!; expect(context.conversationId).toBe('conversation');
  context.close(); expect(close).toHaveBeenCalledTimes(1);
  bridge.project('conversation', selection('Another brief', 'other'), false, fallback, close);
  expect(context.signal.aborted).toBe(true);
  expect(unmounted).toBe(1);
  expect(element.textContent).toBe('');
  dispose(); context.close();
  expect(unmounted).toBe(1);
  expect(close).toHaveBeenCalledTimes(1);
});

test('renderer failures stay in their panel and a corrected payload can render again', async () => {
  const registry: ChatArtifactRenderers = { project_brief: context => {
    const { summary } = context.artifact.content as { summary: string };
    if (summary === 'invalid') throw Error('Invalid host data');
    return h('p', summary);
  } };
  const bridge = createVueArtifactRendererBridge(() => registry); disposers.push(bridge.dispose);
  const element = document.createElement('div'); document.body.append(element);
  const view = bridge.project('conversation', selection('invalid'), false, fallback, () => {})!;
  if (view.body?.kind !== 'prepared') throw Error('Missing renderer');
  view.body.mount(element, document.createElement('div')); await nextTick();
  expect(element.querySelector('[role="alert"]')?.textContent).toBe('Couldn’t display this artifact.');
  bridge.project('conversation', selection('Recovered'), false, fallback, () => {}); await nextTick(); await nextTick();
  expect(element.textContent).toContain('Recovered');
  bridge.dispose();
  expect(element.textContent).toBe('');
  expect(bridge.project('conversation', selection(), false, fallback, () => {})).toBe(fallback);
});

test('inline reference tables leave the standard download available without taking over draft actions', () => {
  const render = () => h('p', 'Sales model');
  const bridge = createVueArtifactRendererBridge(() => ({ data_dictionary: render, entity_brief: render, draft_agent: render }));
  disposers.push(bridge.dispose);
  const project = (type: string) => {
    const ref = { id: 'brief', type, title: 'Preview', state: 'ready' as const };
    const result = bridge.project('conversation', {
      ref, status: 'ready', value: { ...ref, content: {}, generating: false },
    }, false, fallback, () => {}, 'inline');
    if (result?.status !== 'ready' || result.body.kind !== 'prepared') throw new Error('Missing prepared preview');
    return result.body.actionPlacement;
  };
  expect(project('data_dictionary')).toBeUndefined();
  expect(project('entity_brief')).toBeUndefined();
  expect(project('draft_agent')).toBe('header');
});
