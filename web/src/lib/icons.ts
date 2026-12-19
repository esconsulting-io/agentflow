import { tablerIconPath, tablerIconSource } from "@esconsulting-io/acorn-ui-elements";
import type { TablerIconName } from "@esconsulting-io/acorn-ui-vue";
import type { AppSuppliedIconName } from "./app-icon-paths";
import iconMap from "./icon-map.json" with { type: "json" };

export type AppIconName = keyof typeof iconMap.concepts;

export const appIcons = iconMap.concepts as Readonly<Record<AppIconName, TablerIconName | AppSuppliedIconName>>;

export function nativeAppIcon(name: AppIconName): TablerIconName {
  const icon = appIcons[name] as TablerIconName;
  tablerIconPath(icon);
  return icon;
}

export const appFieldIcon = (name: Extract<AppIconName, `field.${string}`>) => tablerIconSource(nativeAppIcon(name));
export const configurationActionIcon = tablerIconSource(nativeAppIcon("action.configure"));

const chatArtifactIcons: Readonly<Record<string, TablerIconName>> =
  iconMap.chatArtifacts as Readonly<Record<string, TablerIconName>>;

export function chatArtifactIcon(type: string) {
  const fallback = type === "chart" || type.endsWith("_chart") ? "chart-bar" : "file-description";
  return tablerIconSource(Object.hasOwn(chatArtifactIcons, type) ? chatArtifactIcons[type] : fallback);
}
