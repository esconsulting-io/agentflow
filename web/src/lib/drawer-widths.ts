import type { DrawerSize } from '@esconsulting-io/acorn-ui-vue';

const defaultWidths: Record<DrawerSize, number> = { sm: 36, md: 48, lg: 64 };

export function drawerWidth(element: HTMLElement, size: DrawerSize): number {
  const style = getComputedStyle(element);
  const token = style.getPropertyValue(`--acorn-drawer-width-${size}`).trim();
  const amount = Number.parseFloat(token);
  if (token.endsWith('px') && Number.isFinite(amount)) return amount;
  const rem = Number.parseFloat(getComputedStyle(element.ownerDocument.documentElement).fontSize);
  return (token.endsWith('rem') && Number.isFinite(amount) ? amount : defaultWidths[size]) * rem;
}
