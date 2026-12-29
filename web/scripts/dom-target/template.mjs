import { computed, getCurrentInstance, inScope, shallowRef } from "./signals.mjs";

export const Fragment = Symbol("fragment"), Text = Symbol("text"), Comment = Symbol("comment"), Teleport = Symbol("portal");
export const vShow = Symbol("show"), vModelText = Symbol("text-input"), vModelCheckbox = Symbol("checkbox"), vModelRadio = Symbol("radio");
export const openBlock = () => {};
export const defineComponent = options => options;
export const resolveDynamicComponent = type => type || Comment;
export function resolveComponent(name, recursive) {
  const { type } = getCurrentInstance();
  return type.components?.[name] ?? (recursive ? type : name);
}
export const Transition = {
  inheritAttrs: false,
  setup: (_, { attrs, slots }) => () => slots.default?.().map(node =>
    typeof node.type === "string" ? { ...node, motion: { ...attrs } } : node),
};
export const isVNode = value => Boolean(value?.__v_isVNode);
export const toHandlerKey = key => "on" + key[0].toUpperCase() + key.slice(1);
export const camel = name => name.replace(/-([a-z])/g, (_, char) => char.toUpperCase());
export const toDisplayString = value => value == null ? "" : typeof value === "object" ? JSON.stringify(value, null, 2) : String(value);
export const normalizeClass = value => !value ? "" : typeof value === "string" ? value :
  Array.isArray(value) ? value.map(normalizeClass).filter(Boolean).join(" ") : Object.keys(value).filter(k => value[k]).join(" ");
export const normalizeStyle = value => Array.isArray(value) ? Object.assign({}, ...value.map(normalizeStyle)) : value;
export const guardReactiveProps = props => props && { ...props };
export const normalizeProps = props => props;
export function mergeProps(...items) {
  const result = {};
  for (const props of items) for (const [name, value] of Object.entries(props ?? {})) {
    if (name === "class") result.class = normalizeClass([result.class, value]);
    else if (name === "style") result.style = normalizeStyle([result.style, value]);
    else if (/^on[A-Z]/.test(name) && result[name] && result[name] !== value) result[name] = [result[name], value].flat();
    else result[name] = value;
  }
  return result;
}

export function createVNode(type, props, children) {
  if ((typeof type === "string" || type === Teleport) && typeof children?.default === "function") children = children.default();
  return { __v_isVNode: true, type: type || Comment, props: props ?? {}, key: props?.key,
    children, owner: getCurrentInstance(), el: null };
}
export { createVNode as createElementBlock, createVNode as createBlock, createVNode as createElementVNode };
export const createCommentVNode = () => createVNode(Comment);
export const createTextVNode = (text = " ") => createVNode(Text, null, text);
export function h(type, props, children) {
  if (arguments.length === 2 && (Array.isArray(props) || typeof props !== "object" || isVNode(props))) return createVNode(type, null, props);
  return createVNode(type, props, children);
}
export function cloneVNode(node, attrs) {
  const props = mergeProps(node.props, attrs);
  return { ...node, props, key: props.key };
}
export function renderList(source, render) {
  if (!source) return [];
  if (typeof source === "number") return Array.from({ length: source }, (_, index) => render(index + 1, index));
  if (source[Symbol.iterator]) return Array.from(source, (value, index) => render(value, index));
  return Object.keys(source).map((key, index) => render(source[key], key, index));
}
export function withCtx(fn, owner = getCurrentInstance()) {
  return (...args) => inScope(owner, () => fn(...args));
}
export function createSlots(slots, dynamic) {
  for (const item of dynamic.flat(Infinity)) if (item) slots[item.name] = item.fn;
  return slots;
}
export function renderSlot(slots, name, props = {}, fallback) {
  const content = slots[name]?.(props);
  return createVNode(Fragment, { key: props.key ?? name }, content?.length ? content : fallback?.());
}
export function withDirectives(node, directives) { node.directives = directives; return node; }
export function withModifiers(fn, modifiers) {
  return (event, ...args) => {
    for (const key of modifiers) {
      if (key === "stop") event.stopPropagation();
      if (key === "prevent") event.preventDefault();
      if (key === "self" && event.target !== event.currentTarget) return;
      if (["ctrl", "alt", "shift", "meta"].includes(key) && !event[key + "Key"]) return;
      if (["left", "middle", "right"].includes(key) && "button" in event && event.button !== ["left", "middle", "right"].indexOf(key)) return;
      if (key === "exact" && ["ctrl", "alt", "shift", "meta"].some(k => event[k + "Key"] && !modifiers.includes(k))) return;
    }
    return fn(event, ...args);
  };
}
export function withKeys(fn, keys) {
  const aliases = { esc: "escape", space: " ", up: "arrowup", down: "arrowdown", right: "arrowright", left: "arrowleft" };
  return event => {
    if (keys.some(key => (aliases[key] ?? key.replaceAll("-", "")) === event.key?.toLowerCase())) return fn(event);
  };
}

export const useAttrs = () => getCurrentInstance().attrs;
export const useSlots = () => getCurrentInstance().slots;
export const useTemplateRef = key => getCurrentInstance().refs[key] ??= shallowRef(null);
export function useId() {
  const app = getCurrentInstance().appContext;
  return (app.config.idPrefix ?? "af") + "-" + app.id++;
}
export function provide(key, value) { getCurrentInstance().provides[key] = value; }
export function inject(key, fallback) {
  const values = getCurrentInstance()?.provides;
  return values && key in values ? values[key] : fallback;
}
export function mergeModels(a, b) {
  const normalize = value => Array.isArray(value) ? Object.fromEntries(value.map(key => [key, null])) : value;
  return { ...normalize(a), ...normalize(b) };
}
export function useModel(props, key, options = {}) {
  const owner = getCurrentInstance();
  const model = computed({
    get: () => options.get ? options.get(props[key]) : props[key],
    set: value => owner.emit("update:" + key, options.set ? options.set(value) : value),
  });
  model[Symbol.iterator] = function* () { yield model; yield props[key + "Modifiers"] ?? {}; };
  return model;
}
export const createPropsRestProxy = (props, omit) => Object.defineProperties({}, Object.fromEntries(
  Object.keys(props).filter(key => !omit.includes(key)).map(key => [key, { enumerable: true, get: () => props[key] }])));
export function defineAsyncComponent(options) {
  let promise;
  const loader = typeof options === "function" ? options : options.loader;
  let attempts = 0;
  function load() {
    attempts++;
    return loader().catch(error => {
      if (!options.onError) throw error;
      return new Promise((resolve, reject) => options.onError(error, () => resolve(load()), () => reject(error), attempts));
    });
  }
  return { inheritAttrs: false, setup(_, { attrs, slots }) {
    const component = shallowRef();
    (promise ??= load()).then(module => { component.value = module.default ?? module; }, error => {
      if (!options.errorComponent) throw error;
      component.value = options.errorComponent;
    });
    return () => component.value ? h(component.value, attrs, slots) : createCommentVNode();
  }, asyncView: true };
}
