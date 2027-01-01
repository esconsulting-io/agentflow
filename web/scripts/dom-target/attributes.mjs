import { normalizeClass, normalizeStyle, vShow, vModelText, vModelCheckbox, vModelRadio } from "./template.mjs";
import { untracked } from "./signals.mjs";

export const internal = key => key === "key" || key === "ref" || key === "ref_for" || key === "ref_key" || key.startsWith("onVnode");
export function invoke(fn, ...args) {
  if (Array.isArray(fn)) { for (const handler of fn) invoke(handler, ...args); }
  else if (typeof fn === "function") return untracked(() => fn(...args));
}
const events = new WeakMap();
function listen(node, key, handler) {
  const listeners = events.get(node) ?? new Map();
  events.set(node, listeners);
  const existing = listeners.get(key);
  if (existing && handler) { existing.handler = handler; return; }
  const options = {};
  const raw = key.slice(2).replace(/(Capture|Passive|Once)+$/, m => {
    for (const word of m.match(/[A-Z][a-z]+/g)) options[word.toLowerCase()] = true;
    return "";
  });
  const name = raw[0] === ":" ? raw.slice(1) : raw.replace(/\B([A-Z])/g, "-$1").toLowerCase();
  if (existing) {
    node.removeEventListener(name, existing, options);
    listeners.delete(key);
  } else if (handler) {
    const dispatch = event => invoke(dispatch.handler, event);
    dispatch.handler = handler;
    listeners.set(key, dispatch);
    node.addEventListener(name, dispatch, options);
  }
}
function styles(node, prior, next) {
  if (typeof next === "string") { node.style.cssText = next; return; }
  if (typeof prior === "string") node.style.cssText = "";
  else for (const key of Object.keys(prior ?? {})) if (!(key in (next ?? {}))) node.style.removeProperty(key.replace(/[A-Z]/g, c => "-" + c.toLowerCase()));
  for (const [key, item] of Object.entries(next ?? {})) {
    if (key.includes("-")) node.style.setProperty(key, item ?? "");
    else node.style[key] = item ?? "";
  }
}
function property(node, key, prior, value) {
  if (internal(key) || key.startsWith("onUpdate:")) return;
  if (/^on[^a-z]/.test(key)) { listen(node, key, value); return; }
  if (key === "style") { styles(node, prior, value); return; }
  if (key === "class") {
    for (const token of (prior || "").split(/\s+/)) if (token) node.classList.remove(token);
    for (const token of (value || "").split(/\s+/)) if (token) node.classList.add(token);
    return;
  }
  if (key[0] === ".") { node[key.slice(1)] = value; return; }
  if (key[0] === "^") key = key.slice(1);
  if (key === "value" && ["INPUT", "TEXTAREA", "SELECT", "OPTION"].includes(node.tagName)) {
    if (node.value !== String(value ?? "")) node.value = value ?? "";
    return;
  }
  if (key === "textContent" || key === "innerHTML" || key === "indeterminate" ||
    (key in node && typeof node[key] === "boolean" && !key.startsWith("aria-"))) {
    node[key] = typeof node[key] === "boolean" ? value === "" || Boolean(value) : value ?? "";
    return;
  }
  if (value == null || (value === false && /^(disabled|required|readonly|autofocus|multiple|selected|checked|hidden|open|inert|novalidate|allowfullscreen)$/.test(key))) node.removeAttribute(key);
  else node.setAttribute(key, String(value));
}
export function attributes(node, before, view) {
  const next = { ...view.props };
  if ("class" in next) next.class = normalizeClass(next.class);
  if ("style" in next) next.style = normalizeStyle(next.style);
  for (const key of new Set([...Object.keys(before), ...Object.keys(next)])) {
    if (before[key] !== next[key]) property(node, key, before[key], next[key]);
  }
  return next;
}
export function directives(node, view, old, mounted, afterRender) {
  for (const [index, [action, value, arg, modifiers = {}]] of (view.directives ?? []).entries()) {
    if (action === vShow) {
      node.style.display = value ? "" : "none";
    } else if ([vModelText, vModelCheckbox, vModelRadio].includes(action)) {
      const text = action === vModelText;
      if (text) property(node, "value", null, value);
      else node.checked = action === vModelRadio ? node.value === value : Array.isArray(value) ? value.includes(node.value) : Boolean(value);
      listen(node, text && !modifiers.lazy ? "onInput" : "onChange", event => {
        if (event.isComposing) return;
        let next = node.value;
        if (modifiers.trim) next = next.trim();
        if ((modifiers.number || node.type === "number") && next !== "") next = Number(next);
        if (action === vModelCheckbox) next = Array.isArray(value) ?
          (node.checked ? [...value, next] : value.filter(item => item !== next)) : node.checked;
        invoke(view.props["onUpdate:modelValue"], next);
        invoke(view.props[text && !modifiers.lazy ? "onInput" : "onChange"], event);
      });
    } else {
      const binding = { value, arg, modifiers, oldValue: old?.directives?.[index]?.[1] };
      const fn = typeof action === "function" ? action : action?.[mounted ? "mounted" : "updated"];
      // Custom hooks can measure their enclosing layout only after the tree is attached.
      if (fn) afterRender(() => invoke(fn, node, binding, view, old));
    }
  }
}
