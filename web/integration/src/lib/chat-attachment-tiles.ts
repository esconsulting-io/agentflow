import { resolveFileType } from '@es-agentflow/acorn-ui-core';
import { registerFileType, registerTooltip, type FileThumbnailElement, type FileTypeElement } from '@es-agentflow/acorn-ui-elements';
import { chatFilePreviewKind, isChatCodeFile } from './chat-file-preview-kind.js';

export function mountChatAttachmentTiles(root: HTMLElement, signal: AbortSignal) {
  registerFileType();
  registerTooltip();
  const draftPicker = 'acorn-composer > acorn-attachment-picker';
  const draft = 'acorn-composer acorn-attachment-picker acorn-file-thumbnail';
  const sent = ':is([data-acorn-message-images], [data-acorn-message-attachments]) > [data-attachment-id]';
  const selector = `${draft}, ${sent} acorn-file-thumbnail`;
  const tooltips = new Map<HTMLElement, { content?: HTMLElement; title?: HTMLElement }>();
  let hoveredTile: Element | null = null;

  function placeDraftPicker(picker: Element) {
    const frame = picker.parentElement?.querySelector(':scope > .acorn-chat-workflow__composer-frame');
    frame?.prepend(picker);
  }

  function revealRemove(target: EventTarget | null) {
    const tile = target instanceof Element && root.contains(target)
      ? target.closest('[data-acorn-attachment-picker-item]') : null;
    if (tile === hoveredTile) return;
    hoveredTile?.removeAttribute('data-chat-attachment-hovered');
    hoveredTile = tile;
    tile?.setAttribute('data-chat-attachment-hovered', '');
  }

  function measure(name: HTMLElement) {
    const tooltip = tooltips.get(name);
    if (!tooltip) return;
    const { content, title } = tooltip;
    const fullName = name.clientWidth > 0 && name.scrollWidth > name.clientWidth ? name.textContent ?? '' : '';
    if (content && content.textContent !== fullName) content.textContent = fullName;
    if (title !== name) name.removeAttribute('title');
    if (title && title.title !== fullName) {
      if (fullName) title.title = fullName;
      else title.removeAttribute('title');
    }
  }

  const resize = new ResizeObserver(entries => {
    for (const { target } of entries) measure(target as HTMLElement);
  });

  function updateIcon(thumbnail: FileThumbnailElement, identity: Element) {
    const file = thumbnail.file;
    if (!file) return;
    const resolved = resolveFileType(file.name, file.mimeType);
    const previewKind = chatFilePreviewKind(file.name, file.mimeType ?? '');
    const type = resolved.family !== 'file' ? resolved.type
      : isChatCodeFile(file.name) ? 'code' : previewKind ?? resolved.type;
    const existing = identity.querySelector<FileTypeElement>('.chat-draft-file-icon');
    if (existing) {
      if (existing.type !== type) existing.type = type;
      return;
    }
    const icon = root.ownerDocument.createElement('acorn-file-type') as FileTypeElement;
    icon.className = 'chat-draft-file-icon';
    icon.setAttribute('aria-hidden', 'true');
    icon.size = 'xs';
    icon.variant = 'soft';
    icon.type = type;
    identity.prepend(icon);
  }

  function addDraftTooltip(thumbnail: FileThumbnailElement) {
    const inspect = thumbnail.closest('[data-acorn-attachment-picker-item]')?.querySelector(
      '[data-acorn-attachment-picker-actions] > acorn-button:has(+ [data-acorn-attachment-picker-current])',
    );
    const actions = inspect?.parentElement;
    if (!inspect || !actions) return;
    const next = inspect.nextSibling;
    const doc = root.ownerDocument;
    const active = doc.activeElement;
    const tooltip = doc.createElement('acorn-tooltip');
    tooltip.className = 'chat-draft-filename-tooltip';
    const content = doc.createElement('span');
    content.slot = 'content';
    content.popover = 'manual';
    tooltip.append(inspect, content);
    actions.insertBefore(tooltip, next);
    if (active instanceof HTMLElement && inspect.contains(active)) active.focus({ preventScroll: true });
    return content;
  }

  function update(thumbnail: FileThumbnailElement) {
    const identity = thumbnail.querySelector('[data-acorn-file-identity]');
    const name = identity?.querySelector<HTMLElement>('[data-acorn-file-name]');
    if (!identity || !name) return;
    const isDraft = thumbnail.matches(draft);
    if (isDraft) updateIcon(thumbnail, identity);
    if (!tooltips.has(name)) {
      const row = thumbnail.closest<HTMLElement>(sent);
      const content = isDraft ? addDraftTooltip(thumbnail)
        : row?.querySelector<HTMLElement>(':scope > acorn-tooltip > [slot="content"]') ?? undefined;
      tooltips.set(name, { content, title: isDraft ? name : content ? undefined : row ?? undefined });
      resize.observe(name);
    }
    measure(name);
  }

  root.querySelectorAll(draftPicker).forEach(placeDraftPicker);
  root.querySelectorAll<FileThumbnailElement>(selector).forEach(update);
  const observer = new MutationObserver(records => {
    const thumbnails = new Set<FileThumbnailElement>();
    let removedAttachment = false;
    for (const { target, addedNodes, removedNodes } of records) {
      for (const node of addedNodes) {
        if (!(node instanceof Element)) continue;
        if (node.matches(draftPicker)) placeDraftPicker(node);
        node.querySelectorAll(draftPicker).forEach(placeDraftPicker);
      }
      removedAttachment ||= Array.from(removedNodes).some(node => node instanceof Element
        && (node.matches('acorn-file-thumbnail, [data-acorn-file-name]') || node.querySelector('acorn-file-thumbnail, [data-acorn-file-name]')));
      if (!(target instanceof Element) || !target.matches('acorn-file-thumbnail, [data-acorn-file-name]')) continue;
      const thumbnail = target.closest<FileThumbnailElement>(selector);
      if (thumbnail) thumbnails.add(thumbnail);
    }
    thumbnails.forEach(update);
    if (!removedAttachment) return;
    for (const name of tooltips.keys()) {
      if (root.contains(name)) continue;
      resize.unobserve(name);
      tooltips.delete(name);
    }
  });
  observer.observe(root, { childList: true, subtree: true });
  root.addEventListener('pointerover', event => revealRemove(event.target), { signal });
  root.addEventListener('pointerout', event => revealRemove(event.relatedTarget), { signal });
  root.ownerDocument.fonts.addEventListener('loadingdone', () => {
    for (const name of tooltips.keys()) measure(name);
  }, { signal });
  signal.addEventListener('abort', () => {
    observer.disconnect();
    resize.disconnect();
    tooltips.clear();
  }, { once: true });
}
