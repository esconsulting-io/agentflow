import type { ScopeOption, ScopePath } from "../../src/lib/responses/resources/admin_scopes.ts";
import { productId, otherProductId, sdkApiFixture } from "./sdk-agents-api.ts";

export function hierarchy(api: ReturnType<typeof sdkApiFixture>, style: 'standalone' | 'fabrikam' = 'standalone') {
  const provider = api.scopeProviders[0];
  const [childLevel, leafLevel] = style === 'fabrikam' ? ['HQ', 'Account'] : ['Division', 'Squad'];
  const childType = childLevel.toLowerCase(), leafType = leafLevel.toLowerCase();
  provider.levels.push(...[childLevel, leafLevel].map((label, i) => ({ ...provider.levels[0], id: label.toLowerCase(), label, parent_level_id: i ? childType : "product", required: false })));
  const product = api.scopeOptions[0];
  if (style === 'fabrikam') {
    provider.provider_id = provider.id = 'fabrikam';
    product.ref = { ...product.ref, provider: 'fabrikam' };
    api.effectiveByProvider.set('fabrikam', { ...api.effective, provider_id: 'fabrikam' });
  }
  const option = (id: string, label: string, level: string, parent: ScopeOption): ScopeOption => ({ ...product, id, value: id, label, display_name: label, level_id: level, ref: { ...product.ref, scope_type: level, scope_id: id }, parent_level_id: parent.level_id, parent_value: parent.value, parent_ref: parent.ref });
  const second = { ...product, id: otherProductId, value: otherProductId, label: "Second product", display_name: "Second product", ref: { ...product.ref, scope_id: otherProductId } };
  const support = option("division-support", "Support", childType, product), operations = option("division-operations", "Operations", childType, product), research = option("division-research", "Research", childType, second);
  const tier1 = option("squad-one", "Tier 1", leafType, support), tier2 = option("squad-two", "Tier 2", leafType, support), platform = option("squad-platform", "Platform", leafType, operations);
  api.scopeOptions.push(second, support, operations, research, tier1, tier2, platform);
  for (const item of api.scopeOptions) {
    const segments = [item];let parent = item.parent_value;
    while (parent) { const record = api.scopeOptions.find(value => value.value === parent)!;segments.unshift(record);parent = record.parent_value; }
    const path: ScopePath = { provider_id: provider.provider_id, scope: item.ref, path: segments.map(value => value.ref), segments, resolved: true };
    api.scopePaths.set(item.ref.scope_id, structuredClone(path));
  }
  return { provider, product, second, support, operations, research, tier1, tier2, platform };
}
