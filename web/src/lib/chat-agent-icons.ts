import type { AgentSummary } from '@es-agentflow/sdk';
import type { IconSource } from '@esconsulting-io/acorn-ui-core';
import { recordIconColor, recordIconSource, sdkRecordIcon } from './record-icons.ts';
import { isTenantIcon, type TenantIcons } from './tenant-icons.ts';

type AgentGraphic = Pick<AgentSummary, 'icon' | 'icon_display' | 'icon_url' | 'icon_color'>;

export function chatAgentIcons(tenant?: TenantIcons) {
  const images = new Map<string, string | null>();
  return (agent: AgentGraphic, signal: AbortSignal, refresh: () => void): IconSource | undefined => {
    const record = sdkRecordIcon(agent);
    const asset = [record.iconDisplay, record.icon].find(isTenantIcon);
    if (asset && tenant && !signal.aborted) {
      if (!images.has(asset)) {
        images.set(asset, null);
        void tenant.image(asset).then(image => {
          if (signal.aborted) return;
          const url = URL.createObjectURL(image);
          images.set(asset, url);
          signal.addEventListener('abort', () => URL.revokeObjectURL(url), { once: true });
          refresh();
        }, () => images.set(asset, null));
      }
      const src = images.get(asset);
      if (src) return { kind: 'image', src };
    }
    const source = recordIconSource(record);
    if (source.kind === 'image') {
      const url = URL.parse(source.src, location.href);
      if (!url || url.origin !== location.origin) return undefined;
    }
    const color = recordIconColor(record.iconColor);
    return source.kind === 'symbol' && color ? { ...source, color } : source;
  };
}
