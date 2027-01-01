import { clearRender, effect, enqueue, getCurrentInstance, inScope, isRef, shallowReactive, unref, untracked, watchPostEffect } from "./signals.mjs";
import { camel, createCommentVNode, createTextVNode, createVNode, cloneVNode, Fragment, h, isVNode, Text, Comment, Teleport, toHandlerKey } from "./template.mjs";
import { attributes, directives, internal, invoke } from "./attributes.mjs";
export * from "./signals.mjs";
export * from "./template.mjs";

const lifecycle = name => callback => getCurrentInstance()[name].push(callback);
export const onMounted = lifecycle("mounted");
export const onBeforeUpdate = lifecycle("beforeUpdate");
export const onUpdated = lifecycle("updated");
export const onBeforeUnmount = lifecycle("beforeUnmount");
export const onUnmounted = lifecycle("unmounted");
export const onErrorCaptured = lifecycle("errors");
export function useCssVars(read) {
  const owner = getCurrentInstance();
  watchPostEffect(() => {
    const values = read(owner.context);
    const node = owner.tree?.first;
    if (node?.style) for (const [key, value] of Object.entries(values)) node.style.setProperty("--" + key, value);
  });
}
const normalize = value => isVNode(value) ? { ...value } :
  value == null || typeof value === "boolean" ? createCommentVNode() :
    Array.isArray(value) ? createVNode(Fragment, null, value) : createTextVNode(String(value));
function slotList(children) {
  return (Array.isArray(children) ? children : [children]).map(normalize);
}
function reconcile(target, values) {
  for (const key of Object.keys(target)) if (!(key in values)) delete target[key];
  Object.assign(target, values);
}
function inputs(instance, view) {
  const { type, defaults } = instance;
  const data = {}, other = {};
  const schema = Array.isArray(type.props) ? Object.fromEntries(type.props.map(key => [key, {}])) : type.props ?? {};
  const declared = new Set((Array.isArray(type.emits) ? type.emits : Object.keys(type.emits ?? {})).map(camel));
  for (const [name, value] of Object.entries(view.props)) {
    if (internal(name)) continue;
    const key = camel(name);
    if (Object.hasOwn(schema, key)) data[key] = value;
    else if (!name.startsWith("on") || !declared.has(camel(name[2]?.toLowerCase() + name.slice(3)))) other[name] = value;
  }
  for (const [name, spec] of Object.entries(schema)) {
    const kind = spec?.type ?? spec;
    if (data[name] === undefined && spec && Object.hasOwn(spec, "default")) {
      if (!Object.hasOwn(defaults, name)) defaults[name] = typeof spec.default === "function" && kind !== Function ? spec.default(data) : spec.default;
      data[name] = defaults[name];
    } else if (kind === Boolean || (Array.isArray(kind) && kind.includes(Boolean))) {
      if (!(name in data)) data[name] = false;
      else if (data[name] === "" || data[name] === name) data[name] = true;
    }
  }
  reconcile(instance.props, data);
  reconcile(instance.attrs, other);
  const content = view.children;
  const slots = {};
  if (content != null) {
    if (typeof content === "object" && !Array.isArray(content) && !isVNode(content)) {
      for (const [name, fn] of Object.entries(content)) if (typeof fn === "function") slots[name] = (...args) => slotList(fn(...args));
    } else slots.default = () => slotList(typeof content === "function" ? content() : content);
  }
  reconcile(instance.slots, slots);
}
function reference(view, value) {
  let ref = view.props.ref;
  if (typeof ref === "string") ref = view.owner?.refs[ref] ?? view.owner?.state?.[ref];
  if (typeof ref === "function") invoke(ref, value);
  else if (isRef(ref)) {
    if (view.props.ref_for) {
      const values = ref.value ?? [];
      if (value == null) ref.value = values.filter(item => item !== view.el);
      else if (!values.includes(value)) ref.value = [...values, value];
    } else ref.value = value;
  }
}
function hooks(instance, name) {
  inScope(instance, () => {
    for (const hook of instance[name]) invoke(hook);
  });
}
function screen(record, parent, container, anchor, context) {
  const { view } = record;
  const type = view.type;
  const instance = record.instance = {
    type, parent, appContext: context, provides: Object.create(parent?.provides ?? context.provides),
    attrs: shallowReactive({}), props: shallowReactive({}), slots: {}, refs: {}, defaults: {}, state: {},
    cleanup: [], beforeUnmount: [], unmounted: [], mounted: [], beforeUpdate: [], updated: [], errors: [],
    emit(name, ...args) {
      const props = record.view.props;
      return invoke(props[toHandlerKey(camel(name))] ?? props[toHandlerKey(name)], ...args);
    },
  };
  inputs(instance, view);
  const setupContext = {
    slots: instance.slots, attrs: instance.attrs, emit: instance.emit,
    expose(value) { instance.exposed = value; },
  };
  const vars = { $slots: instance.slots, $attrs: instance.attrs, $props: instance.props, $emit: instance.emit, $refs: instance.refs };
  instance.context = new Proxy(vars, {
    get(target, key) {
      if (key === "$el") return instance.tree?.first;
      if (type.asyncView) return instance.tree?.instance?.value[key];
      if (key in target) return target[key];
      if (key in instance.state) return unref(instance.state[key]);
      return instance.props[key];
    },
    set(_, name, value) {
      if (isRef(instance.state[name])) instance.state[name].value = value;
      else instance.state[name] = value;
      return true;
    },
  });
  const setup = inScope(instance, () => type.setup?.(instance.props, setupContext));
  if (setup && typeof setup === "object") instance.state = setup;
  const draw = typeof setup === "function" ? setup : typeof type === "function"
    ? () => type(type.props ? instance.props : instance.attrs, setupContext) : type.render;
  const cache = [];
  const ctx = instance.context;
  const exposed = instance.exposed ? new Proxy(instance.exposed, {
    get(target, key) { return key === "$el" ? instance.tree?.first : unref(target[key]); },
  }) : ctx;
  instance.value = exposed;
  instance.render = inScope(instance, () => effect(() => {
    let result = normalize(draw.call(ctx, ctx, cache, instance.props, ctx, {}, ctx));
    if (![Text, Comment, Fragment, Teleport].includes(result.type)) {
      if (type.inheritAttrs !== false) result = cloneVNode(result, instance.attrs);
      if (record.view.directives?.length) {
        result.directives = [...(result.directives ?? []), ...record.view.directives];
      }
    }
    if (type.asyncView) {
      result = cloneVNode(result, { ref: record.view.props.ref });
      result.owner = record.view.owner;
    }
    result.scopeIds = [type.__scopeId, record.view.owner?.type.__scopeId, ...(record.view.scopeIds ?? [])].filter(Boolean);
    return result;
  }, () => enqueue(update, 1)));
  function update() {
    clearRender(update);
    if (instance.dead) return;
    const first = !instance.tree;
    try {
      if (!first) hooks(instance, "beforeUpdate");
      const result = instance.render();
      untracked(() => {
        const location = instance.tree?.first.parentNode ?? container;
        instance.tree = patch(location, instance.tree, result, first ? anchor : instance.tree.last.nextSibling, instance, context);
        record.first = record.view.el = instance.tree.first;
        record.last = instance.tree.last;
        if (first && !type.asyncView) reference(record.view, exposed);
        if (first || instance.updated.length) enqueue(() => {
          if (!instance.dead) hooks(instance, first ? "mounted" : "updated");
        }, 2);
      });
    } catch (error) {
      for (let owner = parent; owner; owner = owner.parent) {
        if (owner.errors.some(handler => handler(error, exposed, "render") === false)) return;
      }
      throw error;
    }
  }
  update.screenName = type.name ?? type.__name;
  update.depth = parent ? parent.update.depth + 1 : 0;
  instance.update = update;
  update();
}
function remove(record, detach = true) {
  const { instance, view } = record;
  const el = record.first;
  if (detach && view.motion?.onLeave && el.isConnected) {
    invoke(view.motion.onBeforeLeave, el);
    remove(record, false);
    invoke(view.motion.onLeave, el, () => {
      el.parentNode?.removeChild(el);
      invoke(view.motion.onAfterLeave, el);
    });
    return;
  }
  invoke(view.props.onVnodeBeforeUnmount, view);
  if (instance) {
    instance.dead = true;
    hooks(instance, "beforeUnmount");
    hooks(instance, "cleanup");
    if (instance.tree) remove(instance.tree, detach);
    hooks(instance, "unmounted");
  } else {
    const detachChildren = record.to != null || (detach && (view.type === Fragment || view.type === Teleport));
    for (const child of record.children ?? []) remove(child, detachChildren);
    record.removed = true;
    for (const [dir] of view.directives ?? []) invoke(dir?.beforeUnmount, el);
    if (detach) {
      el.remove();
      if (record.last !== el) record.last.remove();
    }
  }
  reference(view, null);
  invoke(view.props.onVnodeUnmounted, view);
}

function move(record, container, anchor) {
  if (record.first.parentNode !== container || record.last.nextSibling === anchor) return;
  moveRange(record, container, anchor);
}

function moveRange(record, container, anchor) {
  let node = record.first;
  while (node) {
    const next = node.nextSibling;
    container.insertBefore(node, anchor);
    if (node === record.last) break;
    node = next;
  }
}

function children(record, container, end, parent, context) {
  const content = record.view.children;
  const views = content == null ? [] : slotList(content);
  const before = record.children ?? [];
  const keys = new Map(before.filter(child => child.view.key != null).map(child => [child.view.key, child]));
  const used = new Set();
  const next = views.map((view, index) => {
    const match = view.key != null ? keys.get(view.key) : before[index];
    if (!match || used.has(match) || match.view.type !== view.type || match.view.key !== view.key) return;
    used.add(match);
    return match;
  });
  for (const child of before) if (!used.has(child)) remove(child);
  let anchor = end;
  for (let i = views.length - 1; i >= 0; i--) {
    const old = next[i];
    if (old && old !== before[i] && old.last.nextSibling !== anchor) move(old, container, anchor);
    next[i] = patch(container, old, views[i], anchor, parent, context);
    if (next[i].first.parentNode === container) anchor = next[i].first;
  }
  record.children = next;
}

function patch(container, old, view, anchor, parent, context) {
  const { type, props } = view;
  if (old && (old.view.type !== type || old.view.key !== view.key)) {
    remove(old);
    old = undefined;
  }
  const prior = old?.view;
  const record = old ?? {};
  record.view = view;
  if (prior?.props.ref && prior.props.ref !== props.ref && typeof prior.props.ref !== "function") reference(prior, null);
  const freshRef = !prior || prior.props.ref !== props.ref;
  if (type === Text || type === Comment) {
    if (!old) {
      record.first = record.last = type === Text ? document.createTextNode("") : document.createComment("");
      container.insertBefore(record.first, anchor);
    }
    if (type === Text && record.first.data !== view.children) record.first.data = view.children;
  } else if (type === Fragment || type === Teleport) {
    if (!old) {
      record.first = document.createTextNode("");
      record.last = document.createTextNode("");
      container.insertBefore(record.first, anchor);
      container.insertBefore(record.last, anchor);
    }
    const to = type === Teleport && !props.disabled ? (typeof props.to === "string" ? document.querySelector(props.to) : props.to) : null;
    if (record.to !== to && old) for (const child of record.children) {
      // Slotted fragments must take both boundary nodes with them when the target changes.
      moveRange(child, to ?? container, to ? null : record.last);
    }
    record.to = to;
    children(record, to ?? container, to ? null : record.last, parent, context);
  } else if (typeof type === "string") {
    if (!old) {
      const svg = type === "svg" || (container instanceof SVGElement && container.localName !== "foreignObject");
      record.first = record.last = svg ? document.createElementNS("http://www.w3.org/2000/svg", type) : document.createElement(type);
      if (view.owner?.type.__scopeId) record.first.setAttribute(view.owner.type.__scopeId, "");
      for (const id of view.scopeIds ?? []) record.first.setAttribute(id, "");
    }
    const element = view.el = record.first;
    record.attrs = attributes(element, record.attrs ?? {}, view);
    children(record, element, null, parent, context);
    if (view.directives?.length) {
      directives(element, view, prior, !old, hook => enqueue(() => {
        if (!record.removed) hook();
      }, 2));
    }
    if (!old) {
      invoke(view.motion?.onBeforeEnter, element);
      container.insertBefore(element, anchor);
      if (view.motion?.onEnter) enqueue(() => {
        if (element.isConnected) invoke(view.motion.onEnter, element, () => invoke(view.motion.onAfterEnter, element));
      }, 2);
    }
    if (freshRef) reference(view, element);
    invoke(old ? props.onVnodeUpdated : props.onVnodeMounted, view, prior);
  } else if (!old) screen(record, parent, container, anchor, context);
  else {
    const instance = record.instance;
    inputs(instance, view);
    instance.update();
    if (freshRef && !type.asyncView) reference(view, instance.value);
  }
  view.el = record.first;
  return record;
}

const roots = new WeakMap();
let counter = 0;
function application() {
  return { config: { idPrefix: "af" + ++counter }, id: 0, provides: Object.create(null) };
}
export function render(view, target) {
  const prior = roots.get(target);
  if (view == null) {
    if (prior) remove(prior);
    roots.delete(target);
    return;
  }
  const root = patch(target, prior, normalize(view), null, null, view.appContext ?? application());
  roots.set(target, root);
  return root.instance?.value;
}
export function createApp(type, props) {
  const appContext = application();
  let target;
  const callbacks = [];
  return {
    config: appContext.config,
    provide(key, value) { appContext.provides[key] = value; return this; },
    onUnmount(callback) { callbacks.push(callback); },
    mount(node) {
      target = node;
      target.replaceChildren();
      const root = h(type, props);
      root.appContext = appContext;
      return render(root, target);
    },
    unmount() {
      for (const callback of callbacks) callback();
      render(null, target);
    },
  };
}
