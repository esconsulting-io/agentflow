import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createZagController } from '../node_modules/@esconsulting-io/acorn-ui-elements/dist/internal/zag.js';

const machine = { initialState: () => 'idle', states: { idle: {} } };

test('a control render reads host properties once and later reads see current values', async () => {
  let value = 'first', reads = 0, rendered: string[] = [];
  const controller = createZagController<{props:{id:string;value:string};state:string},{value:()=>string}>({
    machine,
    props: () => { reads++;return { id: 'control', value }; },
    connect: service => ({ value: () => service.prop('value') }),
    render: api => { rendered = Array.from({ length: 100 }, () => api.value()); },
  });
  try {
    const before = reads;
    value = 'second';controller.refresh();
    assert.equal(reads - before, 1, 'one host snapshot serves every property read in a render');
    assert.deepEqual(rendered, Array(100).fill('second'));
    value = 'third';assert.equal(controller.service.prop('value'), 'third');
    value = 'fourth';assert.equal(controller.api.value(), 'fourth');
    controller.update();assert.deepEqual(rendered, Array(100).fill('fourth'));
  } finally { await controller.dispose(); }
});

test('a render takes its snapshot after property watchers reconcile the host', async () => {
  let revision = 0, enabled = false, rendered: unknown;
  const controller = createZagController<{props:{id:string;revision:number;enabled:boolean};state:string},{enabled:boolean}>({
    machine: { ...machine, watch({ track, prop }: { track: (deps: (() => number)[], fn: () => void) => void; prop: (key: "revision") => number }) {
      track([() => prop('revision')], () => { enabled = revision > 0; });
    } },
    props: () => ({ id: 'watched-control', revision, enabled }),
    connect: service => ({ enabled: service.prop('enabled') }),
    render: api => { rendered = api.enabled; },
  });
  try {
    assert.equal(rendered, false);
    revision++;controller.update();assert.equal(rendered, true);
    revision = 0;controller.update();assert.equal(rendered, false);
  } finally { await controller.dispose(); }
});

test('a failed render releases its snapshot before recovery', async () => {
  let value = 'first', fail = false, rendered: unknown;
  const controller = createZagController<{props:{id:string;value:string};state:string},{value:string}>({
    machine,
    props: () => ({ id: 'recovering-control', value }),
    connect: service => ({ value: service.prop('value') }),
    render: api => { if (fail) throw Error('render failed');rendered = api.value; },
  });
  try {
    fail = true;value = 'failed';assert.throws(() => controller.update(), /render failed/);
    value = 'recovered';assert.equal(controller.api.value, 'recovered');
    fail = false;controller.update();assert.equal(rendered, 'recovered');
  } finally { await controller.dispose(); }
});
