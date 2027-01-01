import type { ComposerPart } from '@es-agentflow/acorn-ui-elements';
import type { ChatMentionTarget } from './live-chat.js';

export function submittedChatPrompt(parts: readonly ComposerPart[], targets?: ReadonlyMap<string, ChatMentionTarget>): string {
  return parts.map(part => {
    if (part.type === 'text') return part.text;
    const target = targets?.get(part.value);
    if (!target?.mentionType) return part.label;
    const id = target.kind === 'context' ? target.reference.ref_id : target.id;
    const system = target.kind === 'context' ? target.reference.ref_system : 'system';
    const attributes = Object.entries({ type: target.mentionType, id, name: part.label, system })
      .filter(([, value]) => value.length > 0)
      .map(([key, value]) => {
        const escaped = value.replaceAll('&', '&amp;').replaceAll('"', '&quot;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');
        return `${key}="${escaped}"`;
      });
    return `<mention ${attributes.join(' ')} />`;
  }).join('');
}
