export function mountChatAgentPickerLayout(root: HTMLElement, signal: AbortSignal) {
  const observed = new Set<Element>();
  const measuredNames = new WeakMap<Element, string>();
  const resize = new ResizeObserver(invalidateLayout);
  let layoutChanged = true;
  let frame: number | undefined;

  function invalidateLayout() {
    layoutChanged = true;
    schedule();
  }

  function schedule() {
    frame ??= requestAnimationFrame(update);
  }

  function update() {
    frame = undefined;
    const next = new Set<Element>();
    for (const row of root.querySelectorAll('[data-acorn-composer-controls]')) {
      const group = row.querySelector(':scope > [data-acorn-chat-picker-group]');
      const picker = group?.querySelector(':scope > acorn-agent-picker');
      if (!group || !picker) continue;
      next.add(row);
      for (const control of row.children) next.add(control);
      for (const control of group.children) next.add(control);
      const trigger = picker.querySelector<HTMLButtonElement>('button[data-acorn-combobox-control]');
      const value = trigger?.querySelector('[data-acorn-dropdown-value]');
      if (!trigger || !value) continue;
      const name = value.querySelector('[data-acorn-picker-label]')?.textContent?.trim() ?? '';
      if (!layoutChanged && measuredNames.get(value) === name) continue;
      if (!trigger.offsetWidth) continue;
      measuredNames.set(value, name);

      trigger.removeAttribute('data-chat-agent-picker-compact');
      const controls = Array.from(row.children, control => control.getBoundingClientRect()).filter(rect => rect.width > 0);
      const first = controls[0];
      const last = controls.at(-1);
      const wraps = first && last && last.top >= first.bottom;
      trigger.toggleAttribute('data-chat-agent-picker-compact', Boolean(wraps));
      if (wraps) value.setAttribute('title', name);
      else value.removeAttribute('title');
    }
    layoutChanged = false;
    for (const element of observed) {
      if (next.has(element)) continue;
      resize.unobserve(element);
      observed.delete(element);
    }
    for (const element of next) {
      if (observed.has(element)) continue;
      resize.observe(element);
      observed.add(element);
    }
  }

  root.ownerDocument.fonts.addEventListener('loadingdone', invalidateLayout, { signal });
  signal.addEventListener('abort', () => {
    if (frame !== undefined) cancelAnimationFrame(frame);
    resize.disconnect();
    observed.clear();
  }, { once: true });
  schedule();
  return schedule;
}
