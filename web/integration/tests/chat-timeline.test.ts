import { expect, test } from 'vitest';
import { registerStructuredContentRenderer, type StructuredContentRendererElement } from '@es-agentflow/acorn-ui-elements';
import { visualArtifactBlocks } from '../src/lib/chat-visual-artifact.js';

test('a timeline refresh clears obsolete progress and keeps the supplied subject independent of status', () => {
  registerStructuredContentRenderer();
  const reader = document.createElement('acorn-structured-content-renderer') as StructuredContentRendererElement;
  const blocks = (item: object) => visualArtifactBlocks({
    id: 'dates', type: 'timeline', title: 'Renewal', generating: false, content: { items: [{ title: 'Call', ...item }] },
  })!;
  reader.blocks = blocks({ status: 'completed' });
  document.body.append(reader);
  try {
    const marker = () => reader.querySelector('[data-acorn-milestone-marker] svg')?.getAttribute('data-acorn-icon');
    expect(reader.textContent).toContain('Completed');
    expect(marker()).toBe('circle-check');
    reader.blocks = blocks({ icon: 'phone', status: 'current' });
    expect(reader.textContent).toContain('Current');
    expect(marker()).toBe('phone');
    reader.blocks = blocks({});
    expect(reader.querySelector('li')?.textContent?.trim()).toBe('Call');
    expect(marker()).toBe('calendar');
    expect(() => blocks({ icon: 'camera' })).toThrow('Unknown timeline icon.');
    reader.blocks = blocks({ icon: 'globe_alt' });
    expect(marker()).toBe('world');
  } finally { reader.remove(); }
});
