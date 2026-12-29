export function register(tag: string, constructor: CustomElementConstructor) {
  const existing = customElements.get(tag);
  if (!existing) customElements.define(tag, constructor);
  else if (existing !== constructor) throw new Error("A different implementation already registered " + tag);
}
