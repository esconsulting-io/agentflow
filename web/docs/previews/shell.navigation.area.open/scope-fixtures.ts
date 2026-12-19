export const previewLevels = [
  { id: "product", label: "Product", parent_level_id: null },
  { id: "department", label: "Department", parent_level_id: "product" },
  { id: "team", label: "Team", parent_level_id: "department" },
];

export const previewProducts = [
  { id: "10000000-0000-4000-8000-000000000001", display_name: "Demo product" },
  { id: "10000000-0000-4000-8000-000000000002", display_name: "Second product" },
];

export const previewScopes = [
  { id: "20000000-0000-4000-8000-000000000001", product_id: previewProducts[0]!.id, parent_id: null, level_id: "department", display_name: "Support" },
  { id: "20000000-0000-4000-8000-000000000002", product_id: previewProducts[0]!.id, parent_id: null, level_id: "department", display_name: "Operations" },
  { id: "20000000-0000-4000-8000-000000000003", product_id: previewProducts[1]!.id, parent_id: null, level_id: "department", display_name: "Research" },
  { id: "30000000-0000-4000-8000-000000000001", product_id: previewProducts[0]!.id, parent_id: "20000000-0000-4000-8000-000000000001", level_id: "team", display_name: "Tier 1" },
  { id: "30000000-0000-4000-8000-000000000002", product_id: previewProducts[0]!.id, parent_id: "20000000-0000-4000-8000-000000000001", level_id: "team", display_name: "Tier 2" },
  { id: "30000000-0000-4000-8000-000000000003", product_id: previewProducts[0]!.id, parent_id: "20000000-0000-4000-8000-000000000002", level_id: "team", display_name: "Internal systems" },
  { id: "30000000-0000-4000-8000-000000000004", product_id: previewProducts[1]!.id, parent_id: "20000000-0000-4000-8000-000000000003", level_id: "team", display_name: "Discovery" },
];

export interface PreviewScopeSelection {
  productId: string;
  scopeIds: string[];
}

export const initialContext = (): PreviewScopeSelection => ({ productId: previewProducts[0]!.id, scopeIds: [] });

export function scopeOptions(selection: PreviewScopeSelection, index: number) {
  const level = previewLevels[index + 1];
  if (!level || index > 0 && !selection.scopeIds[index - 1]) return [];
  return previewScopes.filter((scope) => scope.product_id === selection.productId &&
    scope.level_id === level.id && scope.parent_id === (selection.scopeIds[index - 1] ?? null));
}

export function contextLabels(selection: PreviewScopeSelection) {
  const product = previewProducts.find((candidate) => candidate.id === selection.productId)!;
  const scopes = selection.scopeIds.map((id) => previewScopes.find((scope) => scope.id === id)!.display_name);
  return { product: product.display_name, path: scopes.length ? scopes.join(" / ") : "Product level" };
}

export function validContext(selection: PreviewScopeSelection) {
  if (!previewProducts.some((product) => product.id === selection.productId) || selection.scopeIds.length >= previewLevels.length) return false;
  return selection.scopeIds.every((id, index) => scopeOptions(selection, index).some((scope) => scope.id === id));
}
