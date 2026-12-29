import assert from "node:assert/strict";
import { test } from "node:test";
import { computed, inScope, nextTick, reactive, ref, shallowRef, watch, watchEffect } from "../scripts/dom-target/signals.mjs";
import { createVNode, resolveComponent, withCtx } from "../scripts/dom-target/template.mjs";

test("a generated screen batches input changes and drops stale dependencies", async () => {
  const record = reactive({ first: "initial", second: "saved", key: "first" });
  const displayed = computed(() => record[record.key]);
  const history: string[] = [];
  const stop = watchEffect(() => { history.push(displayed.value); });
  record.first = "draft";
  record.key = "second";
  await nextTick();
  record.first = "obsolete";
  await nextTick();
  assert.deepEqual(history, ["initial", "saved"]);
  stop();
  record.second = "late";
  await nextTick();
  assert.equal(history.length, 2);
});

test("unmounting a screen cancels queued reads, cleans up the last read and releases its watchers", async () => {
  const owner = { type: {}, cleanup: [] as (() => void)[] };
  const scope = shallowRef("first");
  const log: string[] = [];
  inScope(owner, () => watch(scope, (value: string, _: unknown, clean: (fn: () => void) => void) => {
    log.push(value);
    clean(() => log.push("stop " + value));
  }, { immediate: true, flush: "post" }));
  scope.value = "second";
  await nextTick();
  scope.value = "third";
  for (const dispose of owner.cleanup) dispose();
  await nextTick();
  assert.deepEqual(log, ["first", "stop first", "second", "stop second"]);
});

test("a slot keeps its original screen scope for recursive components and dynamic links", () => {
  const owner = { type: { name: "Field" } };
  const slot = inScope(owner, () => withCtx(() => [createVNode(resolveComponent("Field", true), {}, "Name")]));
  const link = createVNode("a", { href: "/records" }, { default: slot });
  assert.equal(link.children[0].type, owner.type);
  assert.equal(link.children[0].owner, owner);
});

test("updating selections in a reactive set notifies only on a change", async () => {
  const selected = ref(new Set<string>());
  const values: string[] = [];
  const stop = watchEffect(() => { values.push([...selected.value].join()); });
  selected.value.add("one");
  await nextTick();
  selected.value.add("one");
  await nextTick();
  selected.value.delete("one");
  await nextTick();
  stop();
  assert.deepEqual(values, ["", "one", ""]);
});
